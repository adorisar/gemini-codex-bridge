import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from test_workflow import restore_v11_schema

from bridge.auth import principal
from bridge.cli import init
from bridge.codex import Codex
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.drive_mirror import DriveMirror
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.worker import Worker


class Protocol(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(
            dir=os.environ.get("GCB_TEST_TEMP_DIR", "/tmp"), prefix="mcp-"
        )
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "work"
        self.ws.mkdir()
        self.cfg = self.root / "settings.toml"
        self.cfg.write_text(
            f'workspace = "{self.ws}"\nstate = "{self.root / "state"}"\n'
        )
        self.settings = Settings.load(self.cfg)

    def test_memory_configuration_accepts_legacy_and_explicit_override(self):
        with self.cfg.open("a") as config:
            config.write('hikari = ["legacy-memory", "stdio"]\n')
            config.write('macos_notifier = "~/Applications/Custom Bridge.app/helper"\n')
        settings = Settings.load(self.cfg)
        self.assertEqual(settings.memory_server, ("legacy-memory", "stdio"))
        self.assertEqual(
            settings.macos_notifier,
            Path.home() / "Applications/Custom Bridge.app/helper",
        )

        legacy = self.cfg.read_text()
        for override, expected in (
            ('["new-memory", "stdio"]', ("new-memory", "stdio")),
            ("[]", ()),
        ):
            with self.subTest(override=override):
                self.cfg.write_text(legacy + f"memory_server = {override}\n")
                self.assertEqual(Settings.load(self.cfg).memory_server, expected)

    def test_init_writes_minimal_configuration_without_reading_codex_config(self):
        home = self.root / "profile"
        codex_config = home / ".codex/config.toml"
        codex_config.parent.mkdir(parents=True)
        codex_config.write_text("this is deliberately invalid TOML")
        target = self.root / "bridge/config.toml"
        with patch("bridge.cli.Path.home", return_value=home):
            init(target, self.ws, self.root / "state")
        self.assertEqual(
            target.read_text(),
            f'workspace = "{self.ws}"\nstate = "{self.root / "state"}"\n',
        )
        self.assertEqual(Settings.load(target).memory_server, ())

    @unittest.skipUnless(shutil.which("git"), "requires Git")
    async def test_stdio_selects_registered_workspaces_and_resolves_bound_links(self):
        extra, foreign = self.root / "miniapp-map", self.root / "other"
        extra.mkdir()
        foreign.mkdir()
        (self.ws / "report.md").write_text("primary report\n")
        (extra / "report.md").write_text("extra report\n")
        (foreign / "secret.md").write_text("outside report\n")
        (extra / "alias.md").symlink_to(foreign / "secret.md")
        subprocess.run(["git", "init", "-q", "--template="], cwd=extra, check=True)
        with self.cfg.open("a") as config:
            config.write(f"extra_workspaces = {json.dumps([str(extra)])}\n")
        store = Store(Settings.load(self.cfg))
        tasks = Tasks(store)
        task = tasks.create(OWNER, "extra", "create")["task_id"]
        tasks.bind(OWNER, task, 0, "extra-thread", "bind")
        link = "codex://threads/extra-thread"
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "bridge.cli", "--config", str(self.cfg), "stdio"],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()

            async def call(name, args, error=None):
                result = await session.call_tool(name, {"task_id": link, **args})
                self.assertEqual(result.isError, error is not None, result.content)
                payload = json.loads(
                    result.content[0].text.removeprefix(
                        f"Error executing tool {name}: "
                    )
                )
                if error:
                    self.assertEqual(payload["code"], error)
                return payload

            self.assertEqual(
                await call("resolve_task", {}), {"task_id": task, "binding_version": 1}
            )
            args = {"workspace": extra.name}
            listing = await call("workspace_list", args)
            self.assertEqual(
                [entry["path"] for entry in listing["entries"]], ["report.md"]
            )
            matches = await call("workspace_search", {**args, "query": "extra"})
            self.assertEqual(
                [entry["path"] for entry in matches["entries"]], ["report.md"]
            )
            self.assertEqual(
                (
                    await call(
                        "workspace_read", {"workspace": str(extra), "path": "report.md"}
                    )
                )["text"],
                "extra report\n",
            )
            self.assertEqual(
                (await call("workspace_read", {"path": "report.md"}))["text"],
                "primary report\n",
            )
            self.assertEqual(
                (await call("workspace_git_diff", args))["status"], "?? report.md"
            )
            for tool, inputs in (
                ("workspace_list", {}),
                ("workspace_search", {"query": "outside"}),
                ("workspace_read", {"path": "secret.md"}),
                ("workspace_git_diff", {}),
            ):
                with self.subTest(tool=tool):
                    await call(
                        tool, {**inputs, "workspace": str(foreign)}, error="unavailable"
                    )
            for path, code in (
                ("alias.md", "unavailable"),
                ("../other/secret.md", "invalid"),
                (str(foreign / "secret.md"), "invalid"),
            ):
                await call("workspace_read", {**args, "path": path}, error=code)

    async def test_real_stdio_client_task_roundtrip(self):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "bridge.cli", "--config", str(self.cfg), "stdio"],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = (await session.list_tools()).tools
            readonly = {t.name for t in tools if t.annotations.readOnlyHint}
            self.assertTrue(
                {
                    "read_codex_history",
                    "list_codex_threads",
                    "workspace_list",
                    "workspace_search",
                    "workspace_read",
                    "workspace_git_diff",
                    "wait_for_run",
                }
                <= readonly
            )
            self.assertNotIn("dispatch_plan", readonly)
            annotations = {tool.name: tool.annotations for tool in tools}
            for destructive, names in (
                (
                    False,
                    (
                        "create_task",
                        "update_task_session",
                        "save_checkpoint",
                        "save_plan",
                        "review_run",
                        "put_attachment",
                        "retain_decision",
                        "bind_codex_thread",
                        "bind_agy_session",
                    ),
                ),
                (True, ("dispatch_plan", "resume_run", "cancel_run")),
            ):
                for name in names:
                    with self.subTest(tool=name):
                        self.assertIs(annotations[name].readOnlyHint, False)
                        self.assertIs(annotations[name].destructiveHint, destructive)
                        self.assertIs(annotations[name].idempotentHint, True)
            new = await session.call_tool(
                "create_task", {"name": "synthetic", "request_key": "k"}
            )
            self.assertFalse(new.isError)
            task = json.loads(new.content[0].text)["task_id"]
            child_result = await session.call_tool(
                "create_task",
                {
                    "name": "验收",
                    "request_key": "child",
                    "parent_task_id": task,
                    "session_name": "棋盘验收",
                },
            )
            self.assertFalse(child_result.isError)
            child = json.loads(child_result.content[0].text)["task_id"]
            changed = await session.call_tool(
                "update_task_session", {"task_id": child, "session_role": "subagent"}
            )
            self.assertFalse(changed.isError)
            self.assertEqual(
                json.loads(changed.content[0].text)["session_role"], "subagent"
            )
            (self.ws / "example.ts").write_text("const value = 42;\n")
            for tool, args, expected in (
                ("workspace_list", {}, "example.ts"),
                ("workspace_search", {"query": "value", "glob": "*.ts"}, "example.ts"),
                ("workspace_read", {"path": "example.ts"}, "const value = 42;"),
            ):
                result = await session.call_tool(tool, {"task_id": task, **args})
                self.assertFalse(result.isError)
                self.assertIn(expected, result.content[0].text)
            call = await session.call_tool(
                "dispatch_plan",
                {
                    "task_id": task,
                    "plan_version": 0,
                    "binding_version": 0,
                    "request_key": "go",
                    "final_plan": "synthetic check",
                    "expected_revision": 0,
                    "source_chat": "@Gemini 开发",
                },
            )
            self.assertFalse(call.isError)
            run = json.loads(call.content[0].text)["run_id"]
            resumed = await session.call_tool("get_task", {"task_id": task})
            self.assertIn(run, resumed.content[0].text)
            opened = json.loads(resumed.content[0].text)
            self.assertEqual(opened["source_chat"], "@Gemini 开发")
            self.assertEqual(opened["children"][0]["task_id"], child)
            self.assertEqual(opened["children"][0]["session_name"], "棋盘验收")
            waiting = await session.call_tool(
                "wait_for_run", {"run_id": run, "timeout_seconds": 0}
            )
            self.assertFalse(waiting.isError)
            snapshot = json.loads(waiting.content[0].text)
            self.assertEqual((snapshot["id"], snapshot["state"]), (run, "queued"))
            self.assertIs(snapshot["timed_out"], True)

    async def test_unbound_task_creates_codex_thread_and_indexes_files_in_workspace(
        self,
    ):
        extra = self.root / "miniapp-life-hub"
        extra.mkdir()
        (extra / "existing.txt").touch()
        store = Store(self.settings)
        mcp = create(store)
        params = {
            "name": "宝石项目",
            "request_key": "new",
            "workspace": extra.name,
            "auto_archive": True,
        }
        with self.assertRaisesRegex(ToolError, '"code": "unavailable"'):
            await mcp.call_tool("create_task", params)
        store.add_workspace(extra)

        async def call(tool, args):
            result = await mcp.call_tool(tool, args)
            return json.loads(result[0].text)

        created = await call("create_task", params)
        task = created["task_id"]
        self.assertEqual(
            await call("create_task", {**params, "workspace": str(extra)}), created
        )
        with self.assertRaisesRegex(ToolError, '"code": "key_conflict"'):
            await mcp.call_tool("create_task", {**params, "workspace": str(self.ws)})
        with store.tx(False) as db:
            self.assertEqual(
                db.execute(
                    "SELECT workspace FROM tasks WHERE id=?", (task,)
                ).fetchone()[0],
                str(extra),
            )
        opened = await call("get_task", {"task_id": task})
        self.assertEqual(opened["workspace"], str(extra))
        found = await call("find_tasks", {"name": "宝石项目"})
        self.assertIs(opened["auto_archive"], True)
        self.assertIs(found["auto_archive"], True)
        self.assertEqual(found["id"], task)
        self.assertEqual(found["workspace"], str(extra))
        run = (
            await call(
                "dispatch_plan",
                {
                    "task_id": task,
                    "plan_version": 0,
                    "binding_version": 0,
                    "request_key": "go",
                    "final_plan": "写入测试产出",
                    "expected_revision": 0,
                },
            )
        )["run_id"]
        thread = {"id": "extra-thread", "cwd": str(extra)}
        turn = {"id": "extra-turn", "status": "completed", "items": []}
        api = Codex(self.settings, store=store)
        api.call = AsyncMock(side_effect=[{"thread": thread}, {}, {"turn": turn}])
        await Worker(store).step(api)
        start_thread, set_name, start_turn = api.call.await_args_list
        self.assertEqual(
            set_name.args,
            ("thread/name/set", {"threadId": "extra-thread", "name": "宝石项目"}),
        )
        self.assertEqual(
            [start_thread.args[0], start_turn.args[0]], ["thread/start", "turn/start"]
        )
        self.assertEqual(start_thread.args[1]["cwd"], str(extra))
        self.assertEqual(start_thread.args[1]["model"], "gpt-6.2-sol")
        self.assertEqual(
            start_thread.args[1]["config"]["model_reasoning_effort"], "high"
        )
        self.assertEqual(start_turn.args[1]["model"], "gpt-6.2-sol")
        self.assertEqual(start_turn.args[1]["effort"], "high")
        self.assertEqual(start_turn.args[1]["cwd"], str(extra))
        self.assertEqual(
            start_turn.args[1]["sandboxPolicy"]["writableRoots"], [str(extra)]
        )

        (extra / "result.txt").write_text("project output")
        (extra / "indexed.txt").write_text("baseline change")
        (self.ws / "unrelated.txt").write_text("primary output")
        turn["items"] = [
            {
                "type": "fileChange",
                "changes": [
                    {"path": "result.txt", "kind": {"type": "add"}},
                    {"path": str(self.ws / "unrelated.txt"), "kind": {"type": "add"}},
                ],
            }
        ]
        api.call.side_effect = [
            {"thread": thread},
            {"data": [turn]},
            {"data": [turn]},
            {"status": "unsubscribed"},
            {},
        ]
        await Worker(Store(self.settings)).step(api)
        release, archive = api.call.await_args_list[-2:]
        self.assertEqual(
            release.args, ("thread/unsubscribe", {"threadId": "extra-thread"})
        )
        self.assertEqual(archive.args, ("thread/archive", {"threadId": "extra-thread"}))
        result = Runs(store).get(OWNER, run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["files"], ["result.txt"])
        self.assertEqual(
            {
                file["path"]: file["sources"]
                for file in result["report"]["produced_files"]
            },
            {"result.txt": ["codex", "workspace"], "indexed.txt": ["workspace"]},
        )

    async def test_mcp_model_and_effort_overrides_on_new_and_bound_sessions(self):
        for i, (bound, task_opts, run_opts, expected) in enumerate(
            [
                (False, {}, {}, {"model": "live-default", "effort": "max"}),
                (
                    False,
                    {"model": "task-model", "reasoning_effort": "low"},
                    {"model": "gpt-6.2-astra", "reasoning_effort": "xhigh"},
                    {"model": "gpt-6.2-astra", "effort": "xhigh"},
                ),
                (
                    True,
                    {},
                    {"model": "gpt-6.2-astra", "reasoning_effort": "xhigh"},
                    {"model": "gpt-6.2-astra", "effort": "xhigh"},
                ),
                (
                    True,
                    {"model": "GPT6.2SOL"},
                    {"reasoning_effort": "ULTRA"},
                    {"model": "gpt-6.2-sol", "effort": "ultra"},
                ),
                (True, {}, {"reasoning_effort": "medium"}, {"effort": "medium"}),
                (True, {}, {}, {}),
            ]
        ):
            with self.subTest(bound=bound, task_opts=task_opts, run_opts=run_opts):
                store = Store(Settings(self.ws, self.root / f"state-{i}"))
                mcp = create(store)
                created = await mcp.call_tool(
                    "create_task",
                    {"name": "task", "request_key": "create", **task_opts},
                )
                task = json.loads(created[0].text)["task_id"]
                thread = {
                    "id": "thread",
                    "cwd": str(self.ws),
                    "status": {"type": "idle"},
                }
                if bound:
                    Tasks(store).bind(OWNER, task, 0, thread["id"], "bind")
                await mcp.call_tool(
                    "dispatch_plan",
                    {
                        "task_id": task,
                        "plan_version": 0,
                        "binding_version": int(bound),
                        "request_key": "dispatch",
                        "final_plan": "test",
                        "expected_revision": 0,
                        **run_opts,
                    },
                )
                worker = Worker(store)
                Store(store.settings).set_codex_defaults("live-default", "max")
                api = Codex(store.settings, store=store)
                api.call = AsyncMock(
                    side_effect=[
                        {"thread": thread},
                        {"thread": thread} if bound else {},
                        {"turn": {"id": "turn"}},
                    ]
                )
                await worker.step(api)
                first, second, turn = (c.args for c in api.call.await_args_list)
                self.assertEqual(turn[0], "turn/start")
                self.assertEqual(
                    {k: turn[1][k] for k in ("model", "effort") if k in turn[1]},
                    expected,
                )
                if bound:
                    self.assertEqual(
                        (first[0], second[0]), ("thread/read", "thread/resume")
                    )
                    self.assertNotIn("model", second[1])
                    self.assertNotIn("model_reasoning_effort", second[1]["config"])
                else:
                    self.assertEqual(first[0], "thread/start")
                    self.assertEqual(first[1]["model"], expected["model"])
                    self.assertEqual(
                        first[1]["config"]["model_reasoning_effort"], expected["effort"]
                    )

    async def test_v10_task_still_dispatches_in_primary_workspace(self):
        store = Store(self.settings)
        created = Tasks(store).create(OWNER, "legacy", "legacy-create")
        task = created["task_id"]
        with store.tx() as db:
            restore_v11_schema(db)
            db.execute("ALTER TABLE tasks DROP COLUMN workspace")
            db.execute("PRAGMA user_version=10")

        migrated = Store(self.settings)
        tasks, runs = Tasks(migrated), Runs(migrated)
        self.assertEqual(tasks.create(OWNER, "legacy", "legacy-create"), created)
        self.assertEqual(
            tasks.create(OWNER, "legacy", "legacy-create", workspace=""), created
        )
        self.assertEqual(tasks.get(OWNER, task)["workspace"], str(self.ws))
        self.assertEqual(tasks.find(OWNER, "legacy")[0]["workspace"], str(self.ws))
        with migrated.tx(False) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
            self.assertEqual(
                db.execute("SELECT workspace FROM tasks").fetchone()[0], ""
            )
        run = runs.dispatch(OWNER, task, 0, 0, "legacy-go", "fixture", 0)["run_id"]
        api = Codex(self.settings, store=migrated)
        api.call = AsyncMock(
            side_effect=[
                {"thread": {"id": "legacy-thread", "cwd": str(self.ws)}},
                {},
                {"turn": {"id": "legacy-turn"}},
            ]
        )
        await Worker(migrated).step(api)
        start, name, turn = api.call.await_args_list
        self.assertEqual(
            name.args,
            ("thread/name/set", {"threadId": "legacy-thread", "name": "legacy"}),
        )
        for method in (start, turn):
            self.assertEqual(method.args[1]["cwd"], str(self.ws))
        self.assertEqual(runs.get(OWNER, run)["state"], "running")

    async def test_task_workspace_rejects_binding_or_run_in_another_workspace(self):
        extra = self.root / "miniapp-life-hub"
        cwd = extra / "packages"
        cwd.mkdir(parents=True)
        store = Store(self.settings)
        store.add_workspace(extra)
        tasks, runs = Tasks(store), Runs(store)
        task = tasks.create(OWNER, "extra", "create", workspace=extra.name)["task_id"]
        thread = "moved-thread"
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            tasks.bind(OWNER, task, 0, thread, "bind", cwd=str(self.ws))
        tasks.bind(OWNER, task, 0, thread, "bind", cwd=str(cwd))
        run = runs.dispatch(OWNER, task, 0, 1, "go", "fixture", 0)["run_id"]
        api = Codex(self.settings, store=store)
        api.call = AsyncMock(
            side_effect=[
                {
                    "thread": {
                        "id": thread,
                        "cwd": str(self.ws),
                        "status": {"type": "idle"},
                    }
                },
                {"status": "notLoaded"},
            ]
        )
        await Worker(store).step(api)
        result = runs.get(OWNER, run)
        self.assertEqual(
            (result["state"], result["error"]), ("failed", "workspace_mismatch")
        )
        self.assertEqual(
            [request.args[0] for request in api.call.await_args_list],
            ["thread/read", "thread/unsubscribe"],
        )

    async def test_bind_codex_thread_backfills_the_registered_workspace(self):
        extra = self.root / "miniapp-life-hub"
        cwd = extra / "packages"
        cwd.mkdir(parents=True)
        store = Store(self.settings)
        store.add_workspace(extra)
        mcp = create(store)

        async def call(tool, **params):
            result = await mcp.call_tool(tool, params)
            return json.loads(result[0].text)

        task = (await call("create_task", name="late binding", request_key="create"))[
            "task_id"
        ]
        binding = dict(
            task_id=task,
            binding_version=0,
            thread_id="extra-thread",
            request_key="bind",
        )
        with store.tx(False) as db:
            self.assertEqual(store.task(db, OWNER, task)["workspace"], "")
        with patch("bridge.tasks.Codex", autospec=True) as factory:
            api = factory.return_value.__aenter__.return_value
            api.thread = AsyncMock(return_value={"cwd": str(cwd)})
            self.assertEqual(
                await call("bind_codex_thread", **binding), {"binding_version": 1}
            )
            self.assertEqual(
                await call("bind_codex_thread", **binding), {"binding_version": 1}
            )
            api.thread.return_value = {"cwd": str(self.ws)}
            with self.assertRaisesRegex(ToolError, "workspace_mismatch"):
                await call(
                    "bind_codex_thread",
                    **{
                        **binding,
                        "binding_version": 1,
                        "thread_id": "other",
                        "request_key": "other",
                    },
                )
        with store.tx(False) as db:
            self.assertEqual(store.task(db, OWNER, task)["workspace"], str(extra))
        self.assertEqual(
            (await call("get_task", task_id=task))["workspace"], str(extra)
        )
        self.assertEqual(
            (await call("find_tasks", name="late binding"))["workspace"], str(extra)
        )

    async def test_http_mcp_enforces_oauth_and_serves_metadata(self):
        issuer = "https://id.example.test"
        resource = "https://mcp.example.test/mcp"
        settings = Settings(
            self.ws,
            self.root / "state",
            agy=("fixture-agy", "acp", "--sandbox"),
            oauth={
                "issuer": issuer,
                "jwks": issuer + "/keys",
                "resource": resource,
                "creators": [principal(issuer, "alice")],
            },
        )
        store = Store(settings)
        app = create(store, True).streamable_http_app()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        def token(aud, scope="bridge", subject="alice"):
            return jwt.encode(
                {
                    "iss": issuer,
                    "aud": aud,
                    "sub": subject,
                    "scope": scope,
                    "exp": int(time.time()) + 300,
                },
                key,
                algorithm="RS256",
            )

        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "create_task",
                "arguments": {"name": "synthetic", "request_key": "go"},
            },
        }
        headers = {"accept": "application/json, text/event-stream"}
        with patch(
            "jwt.PyJWKClient.get_signing_key_from_jwt",
            return_value=SimpleNamespace(key=key.public_key()),
        ):
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="https://mcp.example.test",
                    headers=headers,
                ) as client,
            ):
                denied = await client.post("/mcp", json=msg)
                self.assertEqual(denied.status_code, 401)
                metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
                self.assertEqual(metadata.json()["resource"], resource)
                for aud, scope, expected in [
                    (issuer, "bridge", 401),
                    (resource, "other", 403),
                    (resource, "bridge", 200),
                ]:
                    reply = await client.post(
                        "/mcp",
                        json=msg,
                        headers={"authorization": "Bearer " + token(aud, scope)},
                    )
                    self.assertEqual(reply.status_code, expected, reply.text)
                self.assertFalse(reply.json()["result"]["isError"])
                task = json.loads(reply.json()["result"]["content"][0]["text"])[
                    "task_id"
                ]
                unauthorized = await client.post(
                    "/mcp",
                    json={
                        **msg,
                        "params": {
                            "name": "workspace_list",
                            "arguments": {"task_id": task},
                        },
                    },
                    headers={"authorization": "Bearer " + token(resource)},
                )
                self.assertTrue(unauthorized.json()["result"]["isError"])
                reply = await client.post(
                    "/mcp",
                    json=msg,
                    headers={
                        "authorization": "Bearer " + token(resource, subject="bob")
                    },
                )
                self.assertTrue(reply.json()["result"]["isError"])

                tasks = Tasks(store)
                agy_task = tasks.create(OWNER, "AGY fixture", "create-agy", "agy")[
                    "task_id"
                ]
                subject = "mac-owner"
                collaborator = principal(issuer, subject)
                with (
                    patch("bridge.tasks.Codex") as codex,
                    patch("bridge.tasks.AgyAcp") as agy,
                ):
                    for tool, task_id, id_field in (
                        ("bind_codex_thread", task, "thread_id"),
                        ("bind_agy_session", agy_task, "session_id"),
                    ):
                        with self.subTest(tool=tool):
                            tasks.grant(
                                task_id,
                                collaborator,
                                ["plan", "execute", "history", "private_history"],
                            )
                            reply = await client.post(
                                "/mcp",
                                json={
                                    **msg,
                                    "params": {
                                        "name": tool,
                                        "arguments": {
                                            "task_id": task_id,
                                            "binding_version": 0,
                                            id_field: "fixture-session",
                                            "request_key": tool,
                                        },
                                    },
                                },
                                headers={
                                    "authorization": "Bearer "
                                    + token(resource, subject=subject)
                                },
                            )
                            self.assertEqual(reply.status_code, 200, reply.text)
                            result = reply.json()["result"]
                            self.assertTrue(result["isError"], reply.text)
                            body = result["content"][0]["text"].removeprefix(
                                f"Error executing tool {tool}: "
                            )
                            self.assertEqual(json.loads(body)["code"], "unavailable")
                    codex.assert_not_called()
                    agy.assert_not_called()

    async def test_stdio_drive_tools_are_read_only(self):
        mirror = self.root / "CodexOutputs"
        mirror.mkdir()
        exports = self.ws / "exports"
        exports.mkdir()
        (exports / "review.md").write_text("# Review\n")
        with self.cfg.open("a") as file:
            file.write(f'drive_mirror_dir = "{mirror}"\n')
        store = Store(Settings.load(self.cfg))
        task = Tasks(store).create(OWNER, "drive fixture", "create")["task_id"]
        drive = DriveMirror(store)
        drive.set_policy(OWNER, task, "manual", ["exports"])
        paths = ["exports/review.md"]
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "bridge.cli", "--config", str(self.cfg), "stdio"],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            self.assertTrue(tools["preview_drive_publish"].annotations.readOnlyHint)
            self.assertTrue(tools["get_drive_publish"].annotations.readOnlyHint)
            self.assertNotIn("publish_to_drive", tools)
            preview = await session.call_tool(
                "preview_drive_publish",
                {"task_id": task, "paths": paths},
            )
            self.assertFalse(preview.isError)
            plan = json.loads(preview.content[0].text)
            self.assertEqual(plan["files"][0]["path"], paths[0])
            self.assertNotIn("confirmation", plan)
            with store.tx(False) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM drive_publications").fetchone()[0],
                    0,
                )
            confirmed = drive.manual(OWNER, task, paths)
            job = drive.manual(OWNER, task, paths, confirm=confirmed["confirmation"])
            status = await session.call_tool(
                "get_drive_publish",
                {"task_id": task, "publish_id": job["publish_id"]},
            )
            self.assertFalse(status.isError)
            self.assertEqual(json.loads(status.content[0].text)["state"], "pending")
            self.assertEqual(list(mirror.iterdir()), [])

    @unittest.skipUnless(shutil.which("codex"), "requires local Codex CLI")
    async def test_private_real_app_server_with_isolated_home(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.bind(str(self.root / "probe.sock"))
                probe.listen()
        except PermissionError as exc:
            self.skipTest(f"Sandbox denies a private Unix socket: {exc}")
        home = self.root / "codex-home"
        home.mkdir()
        store = Store(self.settings)
        env = {**os.environ, "CODEX_HOME": str(home)}
        backend = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "bridge.cli",
            "--config",
            str(self.cfg),
            "backend",
            env=env,
            stdin=-3,
            stdout=-3,
            stderr=-3,
        )
        try:
            async with asyncio.timeout(12):
                while not (store.settings.state / "codex.sock").exists():
                    await asyncio.sleep(0.05)
            async with Codex(self.settings) as api:
                self.assertIn("data", await api.call("thread/list", {"limit": 1}))
                thread = await api.new(model="gpt-6.2-astra", reasoning_effort="xhigh")
                self.assertEqual((await api.thread(thread))["id"], thread)
            async with Codex(self.settings) as api:
                await api.prepare(thread)
                self.assertFalse(await api.has_external_turns(thread, set()))
                self.assertIsNone(await api.locate(thread, "unconfirmed", None))
        finally:
            if backend.returncode is None:
                backend.terminate()
            await backend.wait()
