"""Forward an allowlisted set of project-bound external memory operations."""

import asyncio
import hashlib
import json

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .domain import OWNER, Fault, require


class Memory:
    def __init__(self, store):
        self.store = store

    async def call(self, actor, task, method, args):
        require(
            method in ("recall", "read_document", "retain", "receipt", "status"),
            "invalid",
            "未知记忆操作",
        )
        if task is None:
            # The local owner may recall a project group that has only session links.
            require(
                actor == OWNER and method == "recall",
                "unavailable",
                "需要关联任务的记忆权限",
            )
        else:
            with self.store.tx(False) as db:
                self.store.task(db, actor, task, "memory")
        if method == "retain":
            require(actor == OWNER, "unavailable", "长期记忆需要本机审阅")
        settings = self.store.settings
        cmd = settings.memory_server
        if not cmd and method == "recall":
            return {"records": []}
        require(cmd, "memory_unavailable", "未配置外部记忆服务")
        params = StdioServerParameters(
            command=cmd[0], args=list(cmd[1:]), cwd=settings.workspace
        )
        arguments = {**args, "repository": str(settings.workspace)}
        try:
            async with asyncio.timeout(30):
                async with (
                    stdio_client(params) as (reader, writer),
                    ClientSession(reader, writer) as client,
                ):
                    await client.initialize()
                    result = await client.call_tool(method, arguments)
        except (TimeoutError, ExceptionGroup, OSError) as exc:
            raise Fault(
                "memory_unavailable", "外部记忆服务连接失败；按相同记录编号核对回执"
            ) from exc
        if task is not None:
            with self.store.tx(False) as db:
                self.store.task(db, actor, task, "memory")
        require(
            not result.isError,
            "memory_error",
            "请核对外部记忆服务的项目登记或原记录回执",
        )
        if result.structuredContent:
            return result.structuredContent
        value = "\n".join(x.text for x in result.content if x.type == "text")
        try:
            return json.loads(value)
        except ValueError:
            return {"text": value}

    async def retain(self, actor, task, event_id, summary, observed_at, evidence):
        result = await self.call(
            actor,
            task,
            "retain",
            {
                "event_id": event_id,
                "summary": summary,
                "observed_at": observed_at,
                "evidence": evidence,
                "evidence_sha256": hashlib.sha256(evidence.encode()).hexdigest(),
                "reviewed": True,
                "kind": "decision",
                "status": "verified",
                "origin": "user-decision",
            },
        )
        return result

    def propose(self, actor, task, summary, evidence, observed_at, key):
        from .store import uid

        require(
            0 < len(summary.strip()) <= 8000 and 0 < len(evidence.strip()) <= 32000,
            "invalid",
            "请提供结论和可审阅证据",
        )
        with self.store.tx() as db:
            self.store.task(db, actor, task, "memory")

            def record():
                ident = uid()
                body = {
                    "event_id": ident,
                    "summary": summary,
                    "evidence": evidence,
                    "observed_at": observed_at,
                }
                db.execute(
                    "INSERT INTO decisions VALUES(?,?,?,NULL)",
                    (ident, task, json.dumps(body)),
                )
                return {"decision_id": ident, "state": "awaiting_local_review"}

            return self.store.once(
                db,
                actor,
                key,
                "propose_decision",
                [task, summary, evidence, observed_at],
                record,
            )

    def candidate(self, ident):
        with self.store.tx(False) as db:
            r = db.execute("SELECT * FROM decisions WHERE id=?", (ident,)).fetchone()
            require(r, "unavailable", "找不到候选记忆")
            return {
                "task": r["task"],
                "record": json.loads(r["body"]),
                "receipt": json.loads(r["receipt"]) if r["receipt"] else None,
            }

    async def approve(self, ident):
        candidate = self.candidate(ident)
        if candidate["receipt"] is not None:
            return candidate["receipt"]
        receipt = await self.retain(OWNER, candidate["task"], **candidate["record"])
        with self.store.tx() as db:
            db.execute(
                "UPDATE decisions SET receipt=? WHERE id=?",
                (json.dumps(receipt), ident),
            )
        return receipt
