"""A single local worker owns submission. Ambiguous runs retain their task and thread."""

import asyncio
import fcntl
import json
import logging
import random
import signal
import sqlite3
import sys
import time
from collections import deque
from contextlib import suppress
from datetime import datetime
from functools import partial

from . import assets, produced_files
from .agy_acp import PERMISSION_CANCELLED, AgyAcp, AgyDisconnected, OutgoingFrameError
from .agy_errors import WAIT_ERRORS, AgyRpcError
from .agy_transport import CleanupError
from .codex import (
    THREAD_LOCKED_ACTION,
    TURN_OUTCOMES,
    Codex,
    DesktopQueueError,
    RpcError,
    execution_cwd,
    open_desktop_thread,
    report,
    validate_workspace,
)
from .domain import (
    ACTIVE,
    DESKTOP_CHECK_ACTION,
    DESKTOP_QUEUE,
    DESKTOP_STOP_ACTION,
    FINISHED,
    Fault,
    classify,
    require,
)
from .interactions import Interactions
from .memory import Memory
from .notifications import MacOSNotifier, RunNotifications
from .runs import Runs
from .store import uid
from .tasks import Tasks

log = logging.getLogger(__name__)
RECONCILE_INTERVAL = 1
CODEX_RECONNECT_INTERVAL = 4
CODEX_RECONNECT_MAX = 60
AGY_CANCEL_TIMEOUT = 15
DESKTOP_TURN_GRACE = 300
DESKTOP_RELEASE_WAIT = 4
DESKTOP_WAKE_DELAY = 6.0
DESKTOP_WAIT_ACTION = "已投递到 Codex Desktop，等待桌面轮次记录"
EXECUTION_ERRORS = (OSError, Fault, RpcError, KeyError, ValueError)


class Worker:
    def __init__(self, store, adapter=Codex, *, agy_adapter=AgyAcp, notifier=None):
        self.store = store
        self.runs = Runs(store)
        self.adapter = partial(Codex, store=store) if adapter is Codex else adapter
        self.agy_adapter = (
            partial(AgyAcp, store=store) if agy_adapter is AgyAcp else agy_adapter
        )
        self.requests = deque()
        self.session = uid()
        self.interactions = Interactions(store)
        self.last_error = {}
        self.reconcile_ready = asyncio.Event()
        self.codex_input_ready = asyncio.Event()
        self.codex_needed = asyncio.Event()
        self.codex = None
        self.notifications = (
            RunNotifications(store, notifier or MacOSNotifier(store.settings))
            if store.settings.macos_notifications
            else None
        )

    def observe(self, msg):
        if "id" in msg:
            self.requests.append(msg)
            self.codex_input_ready.set()
        elif msg["method"] == "turn/completed":
            self.reconcile_ready.set()
        elif (
            msg["method"] == "error"
            and isinstance(params := msg.get("params"), dict)
            and isinstance(params.get("threadId"), str)
            and isinstance(params.get("turnId"), str)
        ):
            self.last_error[params["threadId"], params["turnId"]] = params

    def update(self, run, *, desktop_receipt=None, **fields):
        allowed = {
            "state",
            "intent",
            "error",
            "action",
            "thread",
            "turn",
            "eligible",
            "attempts",
            "retry_at",
        }
        assert fields.keys() <= allowed
        with self.store.tx() as db:
            r = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            if r["state"] in FINISHED:
                return
            if (
                r["delivery"] == DESKTOP_QUEUE
                and r["cancel"]
                and fields.get("intent", r["intent"]) in ("submitting", "accepted")
                and "action" in fields
            ):
                fields["action"] = DESKTOP_STOP_ACTION
            changes = {k: v for k, v in fields.items() if r[k] != v}
            if not changes:
                return
            if changes.get("intent") == "none":
                changes["workspace_before"] = None
            setters = ",".join(f"{k}=?" for k in changes)
            db.execute(
                f"UPDATE runs SET {setters} WHERE id=?", (*changes.values(), run)
            )
            self.store.event(
                db,
                r["task"],
                run,
                changes.get("state", "updated"),
                fields.get("error") or "",
            )
            if desktop_receipt is not None:
                self.store.event(
                    db, r["task"], run, "desktop_queued", json.dumps(desktop_receipt)
                )

    def finish(self, r, state, result, code=None, action=None):
        with self.store.tx() as db:
            self.runs.finish(db, r, state, result, code, action)

    def bind_started_codex(self, r):
        if r["binding"]:
            return
        with self.store.tx() as db:
            binding = Tasks.add_binding(db, r["task"], r["binding"], r["thread"], False)
            db.execute("UPDATE runs SET binding=? WHERE id=?", (binding, r["id"]))
        r["binding"] = binding

    def may_start(self, r, *, baseline=None, desktop_anchor="", cwd=None):
        with self.store.tx(write=baseline is not None) as db:
            t = self.store.task(db, r["actor"], r["task"], "execute")
            self.runs.require_worktree(db, t)
            self.runs.require_delivery(
                db,
                r["actor"],
                r["task"],
                r["executor"],
                r["thread"],
                r["delivery"],
                allow_unbound=not r["binding"],
            )
            if r["private"]:
                self.store.task(db, r["actor"], r["task"], "private_history")
            if (t["binding"], t["plan"], t["executor"]) != (
                r["binding"],
                r["plan"],
                r["executor"],
            ):
                raise Fault("stale_target", "计划或绑定有变化，重新确认")
            cancelled = db.execute(
                "SELECT cancel FROM runs WHERE id=?", (r["id"],)
            ).fetchone()[0]
            if not cancelled and baseline is not None:
                if cwd:
                    require(
                        self.store.match_workspace(cwd, db=db) == r["workspace"],
                        "workspace_mismatch",
                        "执行的工作区登记已变更，请重新核对目标",
                    )
                db.execute(
                    "UPDATE runs SET intent='submitting',workspace_before=? WHERE id=?",
                    (baseline, r["id"]),
                )
                self.store.event(db, r["task"], r["id"], "submitting", desktop_anchor)
            return not cancelled

    async def prepare_desktop(self, api, r):
        thread = r["thread"]
        metadata = await api.thread(thread)
        if metadata["status"]["type"] == "notLoaded":
            return metadata.get("cwd")
        # Only this connection can be unsubscribed. Wait for the private
        # backend to unload before publishing a message it might otherwise take.
        await self.release_codex(api, r["id"], thread)
        try:
            async with asyncio.timeout(DESKTOP_RELEASE_WAIT):
                metadata = await api.thread(thread)
                while metadata["status"]["type"] != "notLoaded":
                    await asyncio.sleep(0.1)
                    metadata = await api.thread(thread)
                return metadata.get("cwd")
        except TimeoutError as exc:
            raise Fault(
                "busy", "桥接 App Server 尚未卸载目标线程，等待释放写锁"
            ) from exc

    async def mark_external_context(self, api, r, turn=None):
        if r["private"]:
            return
        with self.store.tx(False) as db:
            known = {
                row[0]
                for row in db.execute(
                    "SELECT turn FROM runs WHERE task=? AND thread=? AND turn IS NOT NULL",
                    (r["task"], r["thread"]),
                )
            }
        if turn:
            known.add(turn["id"])
        extra_input = (
            turn
            and sum(item["type"] == "userMessage" for item in turn.get("items", [])) > 1
        )
        if extra_input or await api.has_external_turns(r["thread"], known):
            with self.store.tx() as db:
                db.execute(
                    "UPDATE bindings SET private=1 WHERE task=? AND version=?",
                    (r["task"], r["binding"]),
                )
                db.execute("UPDATE runs SET private=1 WHERE id=?", (r["id"],))
                owner = db.execute(
                    "SELECT owner FROM tasks WHERE id=?", (r["task"],)
                ).fetchone()[0]
                if self.store.settings.is_workspace_owner(owner):
                    Tasks(self.store).grant_private_history(db, r["task"], owner)
                self.store.event(db, r["task"], r["id"], "private_context_detected")
            r["private"] = 1

    async def dispatch(self, api, r):
        settings = self.store.settings
        agy = r["executor"] == "agy"
        desktop = r["delivery"] == DESKTOP_QUEUE
        bound = bool(r["binding"])
        expected_workspace = r["task_workspace"] or None
        if not self.may_start(r):
            if not agy:
                self.finish(r, "cancelled", {"reason": "cancelled before submit"})
            return False
        with self.store.tx(False) as db:
            snapshot = db.execute(
                """SELECT p.body,p.required_memory,p.assets,t.session_name,t.name,t.model,t.reasoning_effort
                   FROM plans p JOIN tasks t ON t.id=p.task WHERE p.task=? AND p.version=?""",
                (r["task"], r["plan"]),
            ).fetchone()
            codex_options = {}
            if not agy:
                defaults = {} if bound else self.store.codex_defaults(db)
                for field in ("model", "reasoning_effort"):
                    if value := r[field] or snapshot[field] or defaults.get(field):
                        codex_options[field] = value
        plan = snapshot["body"]
        evidence = []
        for ident in json.loads(snapshot["required_memory"]):
            record = await Memory(self.store).call(
                r["actor"], r["task"], "read_document", {"document_id": ident}
            )
            require(
                isinstance(record, dict) and not record.get("superseded"),
                "memory_error",
                "必需记忆已被更正，请核对来源",
            )
            evidence.append({"document_id": ident, "record": str(record)[:4000]})
        if evidence:
            plan += "\n以下为已指定的项目记忆资料，仅作背景。\n" + json.dumps(
                evidence, ensure_ascii=False
            )
        if desktop and bound:
            cwd = await self.prepare_desktop(api, r)
        elif not bound:
            cwd = execution_cwd(
                self.store,
                expected_workspace or settings.workspace,
                expected_workspace=expected_workspace,
            )
            if not agy:
                self.update(r["id"], intent="allocating", thread="")
            thread = await api.new() if agy else await api.new(cwd=cwd, **codex_options)
            binding = r["binding"]
            with self.store.tx() as db:
                if agy:
                    binding = Tasks.add_binding(db, r["task"], binding, thread, False)
                # Codex can discard a fresh thread with no rollout when unloaded.
                # Save its ID for reconciliation and bind it only once a turn exists.
                db.execute(
                    "UPDATE runs SET binding=?,thread=?,intent='prepare' WHERE id=?",
                    (binding, thread, r["id"]),
                )
            r.update(thread=thread, binding=binding)
            if not agy:
                r["prepared_codex_thread"] = thread
                title = (
                    snapshot["session_name"].strip()
                    or " ".join(snapshot["name"].split())[:60].rstrip()
                )
                try:
                    await api.set_thread_name(thread, title)
                except Exception as exc:
                    log.warning(
                        "Codex thread/name/set failed: run=%s exception=%s",
                        r["id"],
                        type(exc).__name__,
                    )
            if desktop:
                await api.materialize_desktop(thread)
                self.bind_started_codex(r)
                cwd = await self.prepare_desktop(api, r)
                r.pop("prepared_codex_thread", None)
        else:
            if agy:
                cwd = await api.prepare(r["thread"], private=bool(r["private"]))
            else:
                r["prepared_codex_thread"] = r["thread"]
                cwd = await api.prepare(
                    r["thread"], expected_workspace=expected_workspace
                )
        cwd = execution_cwd(self.store, cwd)
        workspace = r["workspace"] = validate_workspace(
            self.store, cwd, expected_workspace=expected_workspace
        )
        self.store.require_writable_workspace(workspace, recursive=True)
        if bound:
            await self.mark_external_context(api, r)
        with self.store.tx() as db:
            previous = db.execute(
                "SELECT report FROM runs WHERE id=?", (r["parent"],)
            ).fetchone()
        inputs, output_instruction = assets.prepare(
            self.store,
            r,
            json.loads(snapshot["assets"]),
            embedded=agy,
            workspace=workspace,
        )
        if agy:
            api.check_inputs(inputs)
        baseline = await asyncio.to_thread(produced_files.capture_baseline, workspace)
        desktop_anchor = ""
        if desktop:
            desktop_anchor = await api.latest_turn(r["thread"])
        if not self.may_start(
            r, baseline=baseline, desktop_anchor=desktop_anchor, cwd=cwd
        ):
            if not agy:
                self.finish(r, "cancelled", {"reason": "cancelled before submit"})
            return False
        if desktop:
            receipt = await api.queue_desktop(
                r["thread"],
                r["id"],
                plan + output_instruction,
                previous[0] if previous else None,
                inputs,
                **({"cwd": cwd} if workspace != settings.workspace else {}),
            )
            self.update(
                r["id"],
                state="running",
                intent="accepted",
                error=None,
                action=DESKTOP_WAIT_ACTION,
                desktop_receipt=receipt,
            )
            return True
        turn = await api.start(
            r["thread"],
            r["id"],
            plan + output_instruction,
            previous[0] if previous else None,
            inputs,
            **({"cwd": cwd} if not agy else {}),
            **codex_options,
        )
        if not agy:
            self.bind_started_codex(r)
        self.update(
            r["id"],
            state="running",
            turn=turn,
            intent="accepted",
            error=None,
            action=None,
        )
        return True

    def desktop_turn_missing(self, r):
        accepted = r["intent"] == "accepted"
        if accepted and r["state"] == "running":
            with self.store.tx(False) as db:
                receipt = db.execute(
                    """SELECT at FROM events WHERE run=? AND kind='desktop_queued'
                       ORDER BY seq DESC LIMIT 1""",
                    (r["id"],),
                ).fetchone()
            if receipt:
                elapsed = time.time() - datetime.fromisoformat(receipt[0]).timestamp()
                if elapsed < DESKTOP_TURN_GRACE:
                    self.update(r["id"], action=DESKTOP_WAIT_ACTION)
                    return elapsed
        self.update(
            r["id"],
            state="uncertain",
            error="desktop_turn_unconfirmed"
            if accepted
            else "desktop_queue_unconfirmed",
            action=DESKTOP_CHECK_ACTION,
        )
        return None

    async def maybe_wake_desktop(self, r, elapsed):
        if (
            elapsed is None
            or elapsed < DESKTOP_WAKE_DELAY
            or r["turn"]
            or not self.store.settings.desktop_queue_wake
            or sys.platform != "darwin"
        ):
            return
        run = r["id"]
        with self.store.tx() as db:
            pending = db.execute(
                """SELECT task,thread FROM runs WHERE id=? AND state='running'
                   AND delivery=? AND intent='accepted' AND cancel=0
                   AND COALESCE(turn,'')='' AND NOT EXISTS (
                       SELECT 1 FROM events WHERE run=runs.id AND kind='desktop_wake'
                   )""",
                (run, DESKTOP_QUEUE),
            ).fetchone()
            if pending is None:
                return
            # Commit the attempt before launching so a restart cannot repeat it.
            self.store.event(
                db, pending["task"], run, "desktop_wake", '{"result":"attempting"}'
            )
        try:
            exit_code = await open_desktop_thread(pending["thread"])
        except TimeoutError:
            detail = {"result": "timeout"}
        except Exception as exc:
            detail = {"result": "error", "exception_type": type(exc).__name__}
        else:
            detail = {
                "result": "failed" if exit_code else "opened",
                "exit_code": exit_code,
            }
        with self.store.tx() as db:
            db.execute(
                "UPDATE events SET detail=? WHERE run=? AND kind='desktop_wake'",
                (json.dumps(detail), run),
            )

    async def reconcile(self, api, r):
        if not r["thread"]:
            self.update(
                r["id"],
                state="uncertain",
                error="unknown_binding",
                action="本机核对创建的空线程",
            )
            return
        # Recheck the workspace without changing which history source locate() reads.
        metadata = await api.thread(r["thread"], cache_rollout=False)
        cwd = metadata["cwd"]
        workspace = r["workspace"] = validate_workspace(
            self.store, cwd, expected_workspace=r["task_workspace"]
        )
        desktop = r["delivery"] == DESKTOP_QUEUE
        desktop_anchor = None
        if desktop and not r["turn"]:
            with self.store.tx(False) as db:
                submitted = db.execute(
                    """SELECT detail FROM events WHERE run=? AND kind='submitting'
                       ORDER BY seq DESC LIMIT 1""",
                    (r["id"],),
                ).fetchone()
            if submitted:
                desktop_anchor = submitted[0] or None
        if desktop_anchor:
            turn = await api.locate(
                r["thread"], r["id"], r["turn"], after_turn=desktop_anchor
            )
        else:
            turn = await api.locate(r["thread"], r["id"], r["turn"])
        if not turn:
            if desktop:
                await self.maybe_wake_desktop(r, self.desktop_turn_missing(r))
                return
            self.update(
                r["id"],
                state="uncertain",
                error="unknown_turn",
                action="核对原线程，保留写入占用",
            )
            return
        status = turn["status"]
        if desktop and status == "interrupted":
            if await api.desktop_turn_running(r["thread"], turn):
                status = "inProgress"
            else:
                # The writer may have completed the turn and unlocked after locate().
                turn = await api.locate(r["thread"], r["id"], turn["id"])
                if not turn:
                    self.desktop_turn_missing(r)
                    return
                status = turn["status"]
        if desktop:
            if not r["turn"] or status in TURN_OUTCOMES:
                await self.mark_external_context(api, r, turn)
        else:
            self.bind_started_codex(r)
        self.update(r["id"], turn=turn["id"], intent="accepted")
        turn_key = (r["thread"], turn["id"])
        if status == "inProgress":
            if desktop:
                self.update(r["id"], state="running", error=None, action=None)
                return
            live = (await api.thread(r["thread"]))["status"]
            if live["type"] != "active":
                self.update(
                    r["id"],
                    state="uncertain",
                    error="inactive_turn",
                    action="持久历史显示运行中，但当前执行器没有活跃线程；核对原进程",
                )
                return
            if r["cancel"]:
                if r["state"] != "cancelling":
                    await api.call(
                        "turn/interrupt",
                        {"threadId": r["thread"], "turnId": turn["id"]},
                    )
                    self.update(r["id"], state="cancelling", error=None, action=None)
            elif not self.interactions.waiting(r["id"]):
                if "waitingOnUserInput" in live.get("activeFlags", []):
                    self.update(
                        r["id"],
                        state="uncertain",
                        error="input_connection_lost",
                        action="等待执行器重发问题，或在本机核对原轮次",
                    )
                    return
                notice = self.last_error.get(turn_key, {})
                self.update(
                    r["id"],
                    state="running",
                    error="upstream_retry" if notice.get("willRetry") else None,
                    action="执行器正在重试" if notice.get("willRetry") else None,
                )
            return
        if status not in TURN_OUTCOMES:
            self.update(
                r["id"], state="uncertain", error="protocol", action="未知轮次状态"
            )
            return
        notice = self.last_error.pop(turn_key, {})
        reason = classify(turn.get("error") or notice.get("error") or {})
        state = TURN_OUTCOMES[status]
        archive = await self.settle(
            r,
            state,
            report(turn),
            produced_files.reported_changes(workspace, turn, cwd=cwd),
            reason.code if state == "failed" else None,
            reason.action if state == "failed" else None,
        )
        self.reconcile_ready.set()
        if archive:
            archived = False
            try:
                if await self.release_codex(api, r["id"], r["thread"]):
                    await api.archive_thread(r["thread"])
                    archived = True
            except Exception as exc:
                log.warning(
                    "Codex thread/archive failed: run=%s exception=%s",
                    r["id"],
                    type(exc).__name__,
                )
            finally:
                Tasks(self.store).finish_archive(
                    r["task"], r["id"], run=r["id"], archived=archived
                )
        elif not desktop:
            await self.release_codex(api, r["id"], r["thread"])

    async def release_codex(self, api, run, thread):
        if getattr(api, "disconnection", (None, None))[0] == 1009:
            # The dead connection no longer owns a subscription.
            return False
        try:
            status = await api.release(thread)
        except Exception as exc:
            code = exc.payload.get("code") if isinstance(exc, RpcError) else None
            log.warning(
                "Codex thread/unsubscribe failed: run=%s exception=%s rpc_code=%s",
                run,
                type(exc).__name__,
                code if type(code) is int else None,
            )
            return False
        else:
            if status != "unsubscribed":
                log.warning("Codex thread/unsubscribe: run=%s status=%s", run, status)
            return True

    async def settle(
        self, r, state, result, changes, code=None, action=None, retry_at=None
    ):
        settings = self.store.settings
        workspace = r.get("workspace", settings.workspace)
        result["files"] = list(changes)[: produced_files.MAX_FILES]
        with self.store.tx(False) as db:
            baseline, overlap = db.execute(
                "SELECT workspace_before,workspace_overlap FROM runs WHERE id=?",
                (r["id"],),
            ).fetchone()
            outputs = json.loads(
                db.execute(
                    "SELECT assets FROM plans WHERE task=? AND version=?",
                    (r["task"], r["plan"]),
                ).fetchone()[0]
            ).get("outputs", [])
        while True:
            identities = {} if settings.drive_mirror_dir else None
            # Existing Drive policies interpret local source paths from the primary root.
            publish_workspace_files = (
                identities is not None and workspace == settings.workspace
            )
            result.update(
                await asyncio.to_thread(
                    produced_files.collect,
                    workspace,
                    baseline,
                    changes,
                    include_workspace=not overlap,
                    identities=identities if publish_workspace_files else None,
                    executor=r["executor"],
                    legacy_workspace=settings.workspace,
                )
            )
            if overlap:
                result["produced_files_scope"] = "run_evidence"
            with self.store.tx() as db:
                # A new run may have been claimed while this run's scan was in flight.
                if (
                    not overlap
                    and db.execute(
                        "SELECT workspace_overlap FROM runs WHERE id=?", (r["id"],)
                    ).fetchone()[0]
                ):
                    overlap = True
                    continue
                if state == "completed":
                    files, errors = assets.collect(
                        self.store, db, r, outputs, workspace=workspace
                    )
                    if files or errors:
                        result.update(attachments=files, attachment_errors=errors)
                    if overlap and files:
                        directory = assets.outdir(workspace, r["id"]).name
                        produced_files.include_attachments(result, directory, files)
                    if errors:
                        state, code, action = (
                            "failed",
                            "missing_deliverable",
                            "核对交付清单和文件，接续时补齐",
                        )
                    elif (
                        r["executor"] == "agy"
                        and not result["summary"].strip()
                        and not files
                        and not result["produced_files"]
                    ):
                        state, code, action = (
                            "failed",
                            "agy_empty_reply",
                            "从原会话核对未返回结果的执行",
                        )
                if r["executor"] == "agy":
                    result["files"] = [
                        entry["path"] for entry in result["produced_files"]
                    ]
                if retry_at is not None:
                    db.execute(
                        "UPDATE runs SET retry_at=? WHERE id=?", (retry_at, r["id"])
                    )
                if result.get("agy_status") == "rpc_rejected":
                    db.execute("UPDATE runs SET turn=NULL WHERE id=?", (r["id"],))
                self.runs.finish(db, r, state, result, code, action)
                if state == "completed" and identities is not None:
                    self.runs.drive.enqueue_run(db, r, result, identities)
                # Claim the archive together with the report so a manual request
                # cannot archive this thread while unsubscribe is still pending.
                eligible_task = db.execute(
                    """SELECT 1 FROM tasks WHERE id=? AND auto_archive=1
                       AND worktree_state NOT IN ('active','conflict') AND plan=?""",
                    (r["task"], r["plan"]),
                ).fetchone()
                if state != "completed" or not eligible_task:
                    return False
                if r["executor"] != "codex" or r["private"]:
                    self.store.set_task_archived(db, r["task"], True)
                    return False
                eligible = db.execute(
                    """SELECT 1 FROM tasks t JOIN bindings b ON b.task=t.id AND b.version=t.binding
                       WHERE t.id=? AND t.auto_archive=1 AND b.executor='codex'
                       AND b.thread=? AND b.private=0""",
                    (r["task"], r["thread"]),
                ).fetchone()
                return bool(eligible) and Tasks.reserve_archive(db, r["task"], r["id"])

    def _fallback_to_desktop_queue(self, current):
        settings = self.store.settings
        if (
            current["executor"] != "codex"
            or current["delivery"] == DESKTOP_QUEUE
            or not current["thread"]
            or not settings.codex_desktop_cli
        ):
            return False
        with self.store.tx() as db:
            row = db.execute(
                "SELECT state,cancel,delivery,intent FROM runs WHERE id=?",
                (current["id"],),
            ).fetchone()
            if (
                not row
                or row["state"] in FINISHED
                or row["cancel"]
                or row["delivery"] == DESKTOP_QUEUE
                or row["intent"] != "prepare"
            ):
                return False
            if db.execute(
                "SELECT 1 FROM events WHERE run=? AND kind='desktop_queue_fallback' LIMIT 1",
                (current["id"],),
            ).fetchone():
                return False
            task = db.execute(
                "SELECT desktop_queue_opt_out FROM tasks WHERE id=?",
                (current["task"],),
            ).fetchone()
            if not task or task["desktop_queue_opt_out"]:
                return False
            has_grant = bool(
                db.execute(
                    """SELECT 1 FROM grants
                       WHERE task=? AND actor=? AND permission='desktop_queue'""",
                    (current["task"], current["actor"]),
                ).fetchone()
            )
            owner_default = (
                settings.default_desktop_queue
                and settings.is_workspace_owner(current["actor"])
            )
            if not (has_grant or owner_default):
                return False
            next_state = "queued" if row["state"] == "dispatching" else row["state"]
            db.execute(
                """UPDATE runs
                   SET delivery=?,state=?,intent='prepare',error='',action='',retry_at=0
                   WHERE id=?""",
                (DESKTOP_QUEUE, next_state, current["id"]),
            )
            self.store.event(
                db,
                current["task"],
                current["id"],
                "desktop_queue_fallback",
                "thread_locked",
            )
            return True

    def failure(self, r, exc):
        diagnostic = {
            "rpc_method": getattr(exc, "rpc_method", None),
            "exception_type": type(exc).__name__,
        }
        for key in ("close_code", "transport_error"):
            if (value := getattr(exc, key, None)) is not None:
                diagnostic[key] = value
        if isinstance(exc, RpcError) and type(exc.payload.get("code")) is int:
            diagnostic["rpc_code"] = exc.payload["code"]
        elif (code := getattr(exc, "rpc_code", None)) is not None:
            diagnostic["rpc_code"] = code
        if isinstance(exc, DesktopQueueError):
            diagnostic.update(
                method="codex queue", exit_code=exc.exit_code, code=exc.code
            )
        detail = json.dumps(diagnostic, separators=(",", ":"))
        with self.store.tx() as db:
            current = dict(
                db.execute("SELECT * FROM runs WHERE id=?", (r["id"],)).fetchone()
            )
            if current["state"] in FINISHED:
                return
            last = db.execute(
                """SELECT detail FROM events WHERE run=? AND kind='rpc_error'
                   ORDER BY seq DESC LIMIT 1""",
                (r["id"],),
            ).fetchone()
            desktop = current["delivery"] == DESKTOP_QUEUE
            if (
                (not desktop and current["state"] != "uncertain")
                or last is None
                or last[0] != detail
            ):
                self.store.event(db, current["task"], r["id"], "rpc_error", detail)
        intent = current["intent"]
        if isinstance(exc, RpcError) and exc.thread_locked:
            if intent == "prepare" and self._fallback_to_desktop_queue(current):
                return
            if intent in ("allocating", "submitting", "accepted"):
                self.update(
                    r["id"],
                    state="uncertain",
                    error="thread_locked",
                    action=THREAD_LOCKED_ACTION,
                )
            else:
                self.finish(
                    r,
                    "failed",
                    {"reason": "thread_locked"},
                    "thread_locked",
                    THREAD_LOCKED_ACTION,
                )
            return
        if isinstance(exc, DesktopQueueError):
            if exc.code == "desktop_queue_unconfirmed":
                self.update(
                    r["id"], state="uncertain", error=exc.code, action=exc.action
                )
            else:
                self.finish(r, "failed", {"reason": exc.code}, exc.code, exc.action)
            return
        if (
            desktop
            and intent == "accepted"
            and not current["turn"]
            and isinstance(exc, (OSError, RpcError))
        ):
            self.desktop_turn_missing(current)
            return
        if (
            isinstance(exc, AgyDisconnected)
            and exc.before_write
            and exc.rpc_method == "session/prompt"
            and intent == "submitting"
        ):
            # This connection died before the first prompt byte was written.
            intent = "prepare"
        if isinstance(exc, CleanupError):
            self.update(
                r["id"],
                state="uncertain",
                intent="cleanup_unconfirmed",
                error=exc.code,
                action=exc.action,
            )
            return
        if (
            isinstance(exc, OutgoingFrameError)
            and exc.rpc_method == "session/prompt"
            and intent == "submitting"
        ):
            self.finish(r, "failed", {"reason": exc.code}, exc.code, exc.action)
            return
        if (
            isinstance(exc, AgyRpcError)
            and intent == "prepare"
            and exc.code in WAIT_ERRORS
        ):
            self.update(
                r["id"],
                state="waiting_quota",
                intent="none",
                error=exc.code,
                action=exc.action,
                retry_at=time.time() + exc.retry_after if exc.retry_after else None,
            )
            return
        if isinstance(exc, RpcError):
            data = exc.payload.get("data") or {}
            reason = classify(data if isinstance(data, dict) else {})
            # Unknown RPC errors can follow acceptance. Only explicit structured rejections prove otherwise.
            rejection = reason.code in {
                "quota",
                "budget",
                "context",
                "rate",
                "auth",
                "invalid",
                "model",
                "permission",
            }
        else:
            reason = None
            rejection = False
        if intent in ("allocating", "submitting") and rejection:
            field = "threadCreated" if intent == "allocating" else "turnCreated"
            rejection = data.get(field) is False
        if intent == "accepted" or (
            intent in ("allocating", "submitting") and not rejection
        ):
            agy = current["executor"] == "agy"
            typed = (
                isinstance(exc, Fault)
                and exc.code == "workspace_mismatch"
                or agy
                and (
                    isinstance(exc, AgyRpcError)
                    and exc.code != "agy_rpc_error"
                    or isinstance(exc, Fault)
                    and exc.code in ("agy_timeout", "agy_cancel_timeout")
                )
            )
            action = (
                "核对原 Antigravity 会话和工作区后由本机所有者处理"
                if agy
                else DESKTOP_CHECK_ACTION
                if desktop
                else "核对原会话和轮次"
            )
            self.update(
                r["id"],
                state="uncertain",
                error=exc.code if typed else "unknown_effect",
                action=exc.action + "。" + action if typed else action,
                retry_at=time.time() + exc.retry_after
                if isinstance(exc, AgyRpcError) and exc.retry_after
                else None,
            )
        elif isinstance(exc, Fault) and exc.code in (
            "memory_error",
            "memory_unavailable",
        ):
            self.update(
                r["id"],
                state="waiting_memory",
                intent="none",
                error=exc.code,
                action=exc.action,
            )
        elif reason and reason.code == "quota":
            reset = data.get("resetsAt")
            self.update(
                r["id"],
                state="waiting_quota",
                intent="none",
                error="quota",
                action=reason.action,
                retry_at=reset
                if isinstance(reset, (int, float)) and reset > 0
                else None,
            )
        elif isinstance(exc, Fault) and exc.code == "busy":
            self.update(
                r["id"],
                state="queued",
                intent="none",
                eligible=time.time() + 10,
                error="busy",
                action=exc.action,
            )
        elif (
            isinstance(exc, (OSError, TimeoutError))
            or (reason and reason.code == "rate")
        ) and current["attempts"] < 3:
            count = current["attempts"] + 1
            self.update(
                r["id"],
                state="queued",
                intent="none",
                attempts=count,
                eligible=time.time()
                + max(
                    2**count + random.uniform(0, 1),
                    data["retryAfter"]
                    if isinstance(exc, RpcError)
                    and isinstance(data.get("retryAfter"), (float, int))
                    else 0,
                ),
            )
        else:
            code = (
                exc.code
                if isinstance(exc, Fault)
                else reason.code
                if reason
                else "dependency"
            )
            action = (
                exc.action
                if isinstance(exc, Fault)
                else reason.action
                if reason
                else "检查本机执行器连接"
            )
            self.finish(r, "failed", {"reason": code}, code, action)

    async def deliver_codex_inputs(self, api):
        for _ in range(len(self.requests)):
            msg = self.requests.popleft()
            opened = self.interactions.open(self.session, msg)
            if opened is None:
                self.requests.append(msg)
            if opened is not False:
                continue
            # Never grant a permission through a model-controlled reply.
            await api.send(
                {
                    "id": msg["id"],
                    "error": {
                        "code": -32601,
                        "message": "Local interactive input required",
                    },
                }
            )
        await self.interactions.deliver(api, self.session)

    async def step_codex(self, api, r):
        try:
            if r["intent"] == "prepare":
                await self.dispatch(api, r)
            else:
                await self.reconcile(api, r)
        except EXECUTION_ERRORS as exc:
            self.failure(r, exc)

    async def run_step(self, api, r):
        try:
            if r["executor"] == "agy":
                await self.run_agy(r)
            else:
                await self.step_codex(api, r)
            with self.store.tx(False) as db:
                current = db.execute(
                    "SELECT state FROM runs WHERE id=?", (r["id"],)
                ).fetchone()[0]
            if current not in ACTIVE:
                self.reconcile_ready.set()
                if thread := r.get("prepared_codex_thread"):
                    await self.release_codex(api, r["id"], thread)
                    self.reconcile_ready.set()
        except sqlite3.DatabaseError:
            log.error("Task storage unavailable during execution: run=%s", r["id"])

    def schedule(self, group, jobs, api):
        for run, job in list(jobs.items()):
            if job.done():
                del jobs[run]
        for r in self.runs.claim_all(codex_online=api is not None, in_flight=jobs):
            if r["id"] in jobs:
                continue
            if r["executor"] == "codex" and api is None:
                continue
            if r["executor"] == "agy" and r["state"] == "uncertain":
                continue
            jobs[r["id"]] = group.create_task(self.run_step(api, r))

    async def step(self, api):
        """Run one poll and wait for the operations it scheduled."""
        await self.deliver_codex_inputs(api)
        async with asyncio.TaskGroup() as group:
            self.schedule(group, {}, api)

    async def reconcile_loop(self, group):
        jobs = {}
        while True:
            self.reconcile_ready.clear()
            try:
                api = self.codex
                if api is None or api.reader.done():
                    api = None
                    if self.runs.has_codex_work():
                        self.codex_needed.set()
                self.schedule(group, jobs, api)
            except sqlite3.DatabaseError:
                log.error("Task storage unavailable; retrying scheduler poll")
            with suppress(TimeoutError):
                await asyncio.wait_for(self.reconcile_ready.wait(), RECONCILE_INTERVAL)

    async def reconcile_agy(self, api, run, session, requests, ready):
        cancelled_at = None
        timed_out = False
        deadline = api.prompt_at + self.store.settings.agy_prompt_timeout_seconds
        result = None
        while result is None:
            ready.clear()
            result = api.completion()
            if result is not None:
                break
            with self.store.tx(False) as db:
                current = db.execute(
                    "SELECT state,cancel FROM runs WHERE id=?", (run,)
                ).fetchone()
            now = time.monotonic()
            try:
                if cancelled_at is None and (current["cancel"] or now >= deadline):
                    timed_out = not current["cancel"]
                    if await api.cancel():
                        cancelled_at = time.monotonic()
                        self.update(
                            run,
                            state="cancelling",
                            error=None,
                            action="Antigravity 执行超时，正在请求停止"
                            if timed_out
                            else None,
                        )
                while requests:
                    message = requests.popleft()
                    if (
                        cancelled_at is not None
                        or not api.prompting
                        or not self.interactions.open_permission(session, run, message)
                    ):
                        await api.reply_permission(message["id"], PERMISSION_CANCELLED)
                if api.prompting:
                    await self.interactions.deliver_permissions(api, session)
            except OSError:
                result = api.completion()
                if result is None:
                    raise
                break
            if not api.prompting:
                continue
            cutoff = (
                cancelled_at + AGY_CANCEL_TIMEOUT
                if cancelled_at is not None
                else deadline
            )
            now = time.monotonic()
            if cancelled_at is not None and now >= cutoff:
                raise Fault(
                    "agy_timeout" if timed_out else "agy_cancel_timeout",
                    "ACP 尚未确认停止",
                )
            if (
                current["state"] == "waiting_input"
                and cancelled_at is None
                and not self.interactions.waiting(run)
            ):
                self.update(run, state="running", error=None, action=None)
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    ready.wait(),
                    min(RECONCILE_INTERVAL, max(0, cutoff - now)),
                )
        if timed_out and result[0] == "cancelled":
            _, report, changes, _, _, retry_at = result
            return (
                "failed",
                report,
                changes,
                "agy_timeout",
                "Antigravity 已确认停止。核对部分产出后再决定是否继续",
                retry_at,
            )
        return result

    async def run_agy(self, r):
        if r["intent"] != "prepare":
            # ACP v1 has no persistent prompt-result lookup. Replay cannot prove
            # that the prompt completed or that its operations stopped.
            self.update(
                r["id"],
                state="uncertain",
                error="unknown_effect",
                action="核对原 Antigravity 会话和工作区后由本机所有者处理",
            )
            return
        if r["cancel"]:
            self.finish(r, "cancelled", {"reason": "cancelled before submit"})
            return
        requests = deque()
        ready = asyncio.Event()
        session = uid()
        try:
            outcome = None
            async with self.agy_adapter(
                self.store.settings,
                requests.append,
                ready.set,
                workspace=r["task_workspace"] or None,
            ) as api:
                try:
                    if await self.dispatch(api, r):
                        outcome = await self.reconcile_agy(
                            api, r["id"], session, requests, ready
                        )
                finally:
                    self.interactions.expire(session)
            if outcome is not None:
                with self.store.tx(False) as db:
                    current = dict(
                        db.execute(
                            "SELECT * FROM runs WHERE id=?", (r["id"],)
                        ).fetchone()
                    )
                current["workspace"] = r["workspace"]
                await self.settle(current, *outcome)
            else:
                self.finish(r, "cancelled", {"reason": "cancelled before submit"})
        except EXECUTION_ERRORS as exc:
            self.failure(r, exc)

    async def expire_inputs(self, session=None):
        while True:
            try:
                self.interactions.expire(session)
                return
            except sqlite3.DatabaseError:
                log.error("Task storage unavailable; retrying input expiry")
                await asyncio.sleep(RECONCILE_INTERVAL)

    async def connect_codex(self):
        reconnect_delay = CODEX_RECONNECT_INTERVAL
        while True:
            await self.codex_needed.wait()
            self.codex_needed.clear()
            close_code = None
            try:
                if not self.runs.has_codex_work():
                    continue
                self.session = uid()
                async with self.adapter(self.store.settings, self.observe) as api:
                    self.codex = api
                    self.reconcile_ready.set()
                    api.reader.add_done_callback(lambda _: self.codex_input_ready.set())
                    try:
                        while not api.reader.done():
                            self.codex_input_ready.clear()
                            await self.deliver_codex_inputs(api)
                            with suppress(TimeoutError):
                                await asyncio.wait_for(
                                    self.codex_input_ready.wait(), RECONCILE_INTERVAL
                                )
                    finally:
                        self.codex = None
                        close_code = getattr(api, "disconnection", (None, None))[0]
            except sqlite3.DatabaseError:
                log.error("Task storage unavailable during Codex input delivery")
            except (OSError, RpcError) as exc:
                close_code = getattr(exc, "close_code", close_code)
                log.warning(
                    "Codex connection unavailable; reconnecting: exception=%s method=%s",
                    type(exc).__name__,
                    getattr(exc, "rpc_method", None),
                )
            finally:
                self.requests.clear()
            await self.expire_inputs(self.session)
            if close_code != 1009:
                reconnect_delay = CODEX_RECONNECT_INTERVAL
            await asyncio.sleep(reconnect_delay)
            if close_code == 1009:
                reconnect_delay = min(CODEX_RECONNECT_MAX, reconnect_delay * 2)

    async def run(self):
        with (self.store.settings.state / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            await self.expire_inputs()
            async with asyncio.TaskGroup() as group:
                if self.notifications:
                    group.create_task(self.notifications.run())
                group.create_task(self.connect_codex())
                await self.reconcile_loop(group)


async def serve_worker(store):
    """Let launchd's SIGTERM unwind the active ACP subprocess context."""
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()

    def stop():
        if not task.cancelling():
            task.cancel()

    signals = (signal.SIGTERM, signal.SIGINT)
    for signum in signals:
        loop.add_signal_handler(signum, stop)
    try:
        await Worker(store).run()
    except asyncio.CancelledError:
        pass
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)
