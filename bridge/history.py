import base64
import hashlib
import hmac
import json
import secrets

from .agy_acp import AGY_PREFIX, AgyAcp
from .codex import Codex, CodexDisconnected, local_turn_page, report, validate_workspace
from .config import match_workspace
from .domain import OWNER, Fault, require
from .produced_files import MAX_FILES, reported_changes
from .workspace_paths import relative_path


class History:
    def __init__(self, store):
        self.store = store
        with store.tx() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS cursor_key(id INTEGER PRIMARY KEY CHECK(id=1),key BLOB NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO cursor_key VALUES(1,?)",
                (secrets.token_bytes(32),),
            )
            self.key = db.execute("SELECT key FROM cursor_key WHERE id=1").fetchone()[0]

    async def list_threads(self, actor, limit):
        settings = self.store.settings
        require(
            settings.is_workspace_owner(actor), "unavailable", "仅本机所有者可发现线程"
        )
        require(1 <= limit <= 100, "invalid", "数量须在 1 到 100 之间")
        async with Codex(settings, store=self.store) as api:
            recent = await api.recent_threads(limit)
        roots = self.store.workspaces
        threads = [
            (item, workspace)
            for item in recent
            if (workspace := match_workspace(roots, item.get("cwd"))) is not None
        ][:limit]
        if not threads:
            return {"threads": []}
        marks = ",".join("?" for _ in threads)
        with self.store.tx(False) as db:
            bound = {
                row["thread"]: row["task"]
                for row in db.execute(
                    f"""SELECT b.thread,b.task FROM bindings b
                    JOIN tasks t ON t.id=b.task AND t.binding=b.version
                    WHERE b.executor='codex' AND b.thread IN ({marks})""",
                    tuple(item["id"] for item, _ in threads),
                )
            }
            entries = []
            for item, workspace in threads:
                thread = item["id"]
                title = item.get("name") or item.get("preview") or ""
                entry = {
                    "thread_id": thread,
                    "title": " ".join(title[:500].split())[:160],
                    "updated_at": item.get("updatedAt"),
                    "workspace": str(workspace),
                    "bound": thread in bound,
                }
                if thread in bound:
                    try:
                        self.store.task(db, actor, bound[thread])
                    except Fault:
                        pass
                    else:
                        entry["task_id"] = bound[thread]
                entries.append(entry)
        return {"threads": entries}

    def encode(self, context, cursor):
        raw = json.dumps([context, cursor], separators=(",", ":")).encode()
        sig = hmac.digest(self.key, raw, hashlib.sha256)
        return base64.urlsafe_b64encode(sig + raw).decode()

    def decode(self, context, token):
        try:
            raw = base64.b64decode(token, altchars=b"-_", validate=True)
            sig, body = raw[:32], raw[32:]
            scope, cursor = json.loads(body)
            require(
                hmac.compare_digest(sig, hmac.digest(self.key, body, hashlib.sha256))
                and scope == context,
                "invalid_cursor",
                "请从当前任务重新读取",
            )
            return cursor
        except (ValueError, TypeError, UnicodeError) as exc:
            raise Fault("invalid_cursor", "游标无效") from exc

    def scope(self, db, actor, task, binding, full, *, executor="codex"):
        t = self.store.task(db, actor, task, "history")
        require(t["binding"] == binding, "stale_binding", "请刷新绑定")
        b = db.execute(
            "SELECT * FROM bindings WHERE task=? AND version=?", (task, binding)
        ).fetchone()
        require(b, "unbound", "本任务尚未绑定")
        require(
            b["executor"] == executor,
            "executor_mismatch",
            "请使用与任务执行器对应的历史读取工具",
        )
        if full or b["private"]:
            self.store.task(db, actor, task, "private_history")
        row = db.execute(
            "SELECT generation FROM grant_versions WHERE task=? AND actor=?",
            (task, actor),
        ).fetchone()
        return b["thread"], row["generation"] if row else 0

    async def read_agy(self, actor, task, binding, limit):
        require(
            self.store.settings.is_workspace_owner(actor),
            "unavailable",
            "仅工作区所有者可读取 Antigravity 会话历史",
        )
        require(1 <= limit <= 20, "invalid", "消息数量须在 1 到 20 之间")
        with self.store.tx(False) as db:
            task = self.store.read_target(db, actor, task)["id"]
            scope = self.scope(db, actor, task, binding, True, executor="agy")
        async with AgyAcp(self.store.settings, store=self.store) as api:
            transcript = await api.read_history(
                scope[0].removeprefix(AGY_PREFIX), limit
            )
        with self.store.tx(False) as db:
            require(
                self.scope(db, actor, task, binding, True, executor="agy") == scope,
                "stale_grant",
                "授权已变更，重新打开任务",
            )
        return transcript

    async def codex_page(self, thread, upstream, page_size, turn_id, allowed):
        local_cursor = upstream if isinstance(upstream, list) else None
        query = dict(
            cursor=local_cursor, limit=page_size, turn_id=turn_id, allowed=allowed
        )
        if turn_id and allowed is not None and turn_id not in allowed:
            return {"data": []}
        local = await local_turn_page(self.store, thread, **query)
        if local is not None:
            require(
                upstream is None or local_cursor is not None,
                "invalid_cursor",
                "本地历史已可用，请从最新轮次重新读取",
            )
            return local
        require(
            local_cursor is None,
            "invalid_cursor",
            "本地历史不可用，请从最新轮次重新读取",
        )
        path_hint = None
        cwd = None
        try:
            async with Codex(self.store.settings, store=self.store) as api:
                metadata = await api.thread(thread)
                cwd = metadata["cwd"]
                path_hint = metadata.get("path")
                if upstream is None and path_hint:
                    local = await local_turn_page(
                        self.store, thread, path_hint=path_hint, cwd=cwd, **query
                    )
                    if local is not None:
                        return local
                if turn_id:
                    turn = await api.locate(thread, "", turn_id)
                    return {"data": [turn] if turn else [], "cwd": cwd}
                return {**await api.page(thread, upstream, limit=page_size), "cwd": cwd}
        except CodexDisconnected as exc:
            if exc.close_code != 1009:
                raise
            if upstream is None:
                local = await local_turn_page(
                    self.store, thread, path_hint=path_hint, cwd=cwd, **query
                )
                if local is not None:
                    return local
            raise Fault(
                "codex_history_too_large",
                "Codex 历史响应超过上限，请从最新轮次重试或核对本地历史文件",
            ) from exc

    async def read(
        self,
        actor,
        task,
        binding,
        cursor,
        full,
        view="messages",
        page_size=3,
        turn_id=None,
    ):
        require(
            view in ("messages", "summary") and 1 <= page_size <= 12,
            "invalid",
            "请选择有效的历史视图和页大小",
        )
        require(
            turn_id is None or (0 < len(turn_id) <= 128 and not cursor),
            "invalid",
            "指定轮次时不能同时使用分页游标",
        )
        with self.store.tx(False) as db:
            task = self.store.read_target(db, actor, task)["id"]
            thread, generation = self.scope(db, actor, task, binding, full)
            allowed_ids = (
                None
                if full
                else {
                    row[0]
                    for row in db.execute(
                        "SELECT turn FROM runs WHERE task=? AND thread=? AND turn IS NOT NULL",
                        (task, thread),
                    )
                }
            )
        context = [actor, task, binding, full, generation]
        upstream = self.decode(context, cursor) if cursor else None
        page = await self.codex_page(thread, upstream, page_size, turn_id, allowed_ids)
        with self.store.tx(False) as db:
            require(
                self.scope(db, actor, task, binding, full) == (thread, generation),
                "stale_grant",
                "授权已变更，重新打开任务",
            )
            allowed = {
                r["turn"]: r["report"]
                for r in db.execute(
                    "SELECT turn,report FROM runs WHERE task=? AND thread=?",
                    (task, thread),
                )
            }
        selected = []
        cwd = page.get("cwd")
        workspace = validate_workspace(self.store, cwd) if page["data"] else None
        for turn in page["data"]:
            if not full and turn["id"] not in allowed:
                continue
            result = report(turn)
            files = list(reported_changes(workspace, turn, cwd=cwd))
            if saved := allowed.get(turn["id"]):
                for entry in json.loads(saved).get("produced_files", []):
                    if path := relative_path(workspace, entry.get("path")):
                        files.append(path)
            result["files"] = list(dict.fromkeys(files))[:MAX_FILES]
            for command in result["commands"]:
                command.pop("command", None)
            if view == "summary" or (actor != OWNER and turn["id"] not in allowed):
                # An imported desktop conversation shares messages and progress.
                # Shell arguments and tool payloads are outside that grant.
                result = {
                    key: result[key] for key in ("summary", "codex_status", "files")
                }
            if view == "summary":
                selected.append({"turn_id": turn["id"], "report": result})
                continue
            texts = []
            for item in turn.get("items", []):
                if item["type"] == "userMessage":
                    texts.extend(
                        x["text"][:8000] for x in item["content"] if x["type"] == "text"
                    )
                elif item["type"] == "agentMessage":
                    texts.append(item.get("text", "")[:8000])
            selected.append(
                {"turn_id": turn["id"], "messages": texts, "report": result}
            )
        nxt = page.get("nextCursor")
        return {
            "status_scope": "recorded_turns" if full else "bridge_turns",
            "status_note": "History reports the turn state recorded by this backend. A different desktop client's live state can be newer."
            if full
            else None,
            "turns": selected,
            "next_cursor": self.encode(context, nxt) if nxt and not turn_id else None,
            **({"truncated": True} if page.get("truncated") else {}),
        }
