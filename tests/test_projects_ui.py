import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from bridge.agy_acp import binding_ref
from bridge.codex import Codex
from bridge.config import Settings
from bridge.domain import DESKTOP_QUEUE, OWNER, Fault
from bridge.local_oauth import PAIR_SECONDS, LocalIssuer
from bridge.projects import Projects
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.web_entry import make_app, run_http


class ProjectPanel(unittest.IsolatedAsyncioTestCase):
    public = "https://bridge.example"
    local = "http://127.0.0.1:8376"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.store, self.mcp, self.app = self.server("local")

    def server(self, mode):
        oauth = {
            "issuer": self.public if mode == "local" else "https://login.example",
            "resource": self.public + "/mcp",
            "mode": mode,
            "jwks": "https://login.example/.well-known/jwks.json",
        }
        store = Store(
            Settings(self.workspace, self.root / ("state-" + mode), oauth=oauth)
        )
        mcp = create(store, remote=True)
        return store, mcp, make_app(mcp, store.settings, store=store)

    def client(self, *, app=None, base_url=None, peer="127.0.0.1", **settings):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app or self.app, client=(peer, 40123)),
            base_url=base_url or self.local,
            **settings,
        )

    async def test_codex_settings_are_live_and_require_direct_same_origin(self):
        url = "/api/ui/settings/codex"
        changes = {
            "default_codex_model": "custom-2",
            "default_codex_reasoning_effort": "ULTRA",
        }
        headers = {"Origin": self.local}
        with patch.dict(os.environ, {"CODEX_HOME": str(self.root)}):
            async with self.client() as client:
                initial = (await client.get(url)).json()
                self.assertEqual(initial["default_codex_model"], "gpt-6.2-sol")
                self.assertEqual(initial["default_codex_reasoning_effort"], "high")
                self.assertEqual(
                    initial["available_efforts"],
                    ["low", "medium", "high", "xhigh", "max", "ultra"],
                )
                saved = await client.patch(url, json=changes, headers=headers)
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertIn("custom-2", saved.json()["available_models"])
                self.assertEqual(
                    saved.json()["default_codex_reasoning_effort"], "ultra"
                )
                for invalid in (
                    {"default_codex_model": ""},
                    {"default_codex_reasoning_effort": "extra"},
                ):
                    response = await client.patch(
                        url, json={**changes, **invalid}, headers=headers
                    )
                    self.assertEqual(response.status_code, 422)
                self.assertEqual((await client.get(url)).json(), saved.json())
                self.assertEqual(
                    (await client.patch(url, json=changes)).status_code, 403
                )
            for peer, origin in (("192.0.2.1", self.local), ("127.0.0.1", self.public)):
                async with self.client(peer=peer, headers={"Origin": origin}) as client:
                    self.assertEqual((await client.get(url)).status_code, 403)
                    self.assertEqual(
                        (await client.patch(url, json=changes)).status_code, 403
                    )
        self.assertEqual(
            Store(self.store.settings).codex_defaults(),
            {"model": "custom-2", "reasoning_effort": "ultra"},
        )

    async def test_pending_pairings_are_pruned_scoped_and_display_only(self):
        issuer = LocalIssuer(self.store.settings)
        now = int(time.time())
        with issuer.transaction() as db:
            db.execute(
                "INSERT INTO clients VALUES (?,?,?)",
                ("client", '{"client_name":"Gemini","client_secret":"private"}', now),
            )
            rows = [(str(i), issuer.resource, now + 100 + i, 0) for i in range(22)]
            rows.extend(
                [
                    ("expired", issuer.resource, now, 0),
                    ("approved", issuer.resource, now + 300, 1),
                    ("other", "https://other.example/mcp", now + 300, 0),
                ]
            )
            db.executemany(
                "INSERT INTO requests VALUES (?, ?, 'client', '{}', ?, ?, ?)",
                [(f"browser-{ref}", ref, *rest) for ref, *rest in rows],
            )
        async with self.client() as local:
            result = await local.get("/api/ui/oauth/pending")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(
            result.json(),
            {
                "oauth_mode": "local",
                "pending": [
                    {
                        "reference": str(i),
                        "client_id": "client",
                        "client_name": "Gemini",
                        "created_at": now + 100 + i - PAIR_SECONDS,
                        "expires_at": now + 100 + i,
                        "approved": False,
                    }
                    for i in range(21, 1, -1)
                ],
            },
        )
        with issuer.transaction() as db:
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM requests WHERE reference='expired'"
                ).fetchone()
            )

    async def test_pairing_requires_direct_local_approval_before_consent(self):
        callback = "https://oauth-redirect.googleusercontent.com/r/panel-test"
        async with self.client(base_url=self.public) as browser, self.client() as local:
            registered = await browser.post(
                "/register", json={"redirect_uris": [callback]}
            )
            self.assertEqual(registered.status_code, 201, registered.text)
            auth = await browser.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": registered.json()["client_id"],
                    "redirect_uri": callback,
                    "code_challenge": "A" * 43,
                    "code_challenge_method": "S256",
                },
            )
            pair = auth.headers["location"]
            page = await browser.get(pair)
            reference = re.search(r"<strong>([A-F0-9]+)</strong>", page.text)[1]
            approve = "/api/ui/oauth/approve"
            pending = "/api/ui/oauth/pending"
            body = {"reference": "  " + reference.lower() + " "}
            origin = {"Origin": self.local}
            async with self.client(peer="192.0.2.8") as remote:
                for client, headers in (
                    (local, {"Origin": self.public}),
                    (local, {**origin, "X-Forwarded-For": "127.0.0.1"}),
                    (remote, origin),
                ):
                    for reply in (
                        await client.get(pending, headers=headers),
                        await client.post(approve, json=body, headers=headers),
                    ):
                        self.assertEqual(reply.status_code, 403)
                        self.assertEqual(reply.json()["error"], "local_only")
            before = (await local.get(pending)).json()["pending"]
            self.assertEqual([row["reference"] for row in before], [reference])
            for value, status in ((None, 400), ("  ", 400), ("missing", 404)):
                reply = await local.post(
                    approve, json={"reference": value}, headers=origin
                )
                self.assertEqual(reply.status_code, status)
                self.assertTrue(reply.json()["message"])
            reply = await local.post(approve, json=body, headers=origin)
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(
                reply.json(),
                {
                    "ok": True,
                    "reference": reference,
                    "message": "已批准本次连接，请回到配对页继续。",
                },
            )
            self.assertEqual((await local.get(pending)).json()["pending"], [])
            consent = await browser.post(pair, headers={"Origin": self.public})
            self.assertIn(callback + "?code=", consent.text)

    async def test_workspace_mode_requires_same_origin_and_persists(self):
        path = str(self.store.settings.workspace)
        args = {"path": path, "mode": "ro"}
        async with self.client() as local:
            for headers in (
                {},
                {"Origin": self.public},
                {"Origin": self.local, "Sec-Fetch-Site": "cross-site"},
            ):
                self.assertEqual(
                    (
                        await local.patch(
                            "/api/ui/workspaces/mode", json=args, headers=headers
                        )
                    ).status_code,
                    403,
                )
            reply = await local.patch(
                "/api/ui/workspaces/mode", json=args, headers={"Origin": self.local}
            )
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()["mode"], "ro")
            with patch.object(Codex, "__aenter__", side_effect=OSError):
                listing = (await local.get("/api/ui/workspaces")).json()
            self.assertEqual(listing["workspaces"][0]["mode"], "ro")
            self.assertEqual(Store(self.store.settings).workspace_mode(path), "ro")
        async with self.client(peer="203.0.113.5") as remote:
            reply = await remote.patch(
                "/api/ui/workspaces/mode",
                json={**args, "mode": "rw"},
                headers={"Origin": self.local},
            )
            self.assertEqual(reply.status_code, 403)
            self.assertEqual(self.store.workspace_mode(path), "ro")

    async def test_through_funnel_and_remote_requests_return_403_before_routing(self):
        for headers in (
            {"X-Forwarded-For": "127.0.0.1"},
            {"Forwarded": ""},
            {"X-Real-IP": "::1"},
            {"Tailscale-User-Login": "test@example.test"},
            {"Tailscale-Funnel-Request": "?1"},
            {"X_Forwarded_Proto": "https"},
            {"X-Forwarded-Host": "bridge.example"},
            {"Via": "1.1 proxy"},
            {"Host": "bridge.example"},
            {"Host": "127.0.0.1:8000"},
        ):
            async with self.client(headers=headers) as client:
                for path in (
                    "/ui",
                    "/ui/",
                    "/api/ui/projects",
                    "/api/ui/workspaces",
                    "/api/ui/tasks",
                    "/api/ui/tasks/fixture/prompts",
                    "/api/ui/unknown/route",
                ):
                    with self.subTest(headers=headers, path=path):
                        response = await client.get(path)
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.json()["error"], "local_only")
                for method, path, data in (
                    (
                        "POST",
                        "/api/ui/projects",
                        {"slug": "spoofed", "name": "spoofed"},
                    ),
                    (
                        "PATCH",
                        "/api/ui/workspaces/mode",
                        {"path": str(self.workspace), "mode": "ro"},
                    ),
                    ("POST", "/api/ui/workspaces", {"path": str(self.root)}),
                    ("DELETE", "/api/ui/workspaces", {"path": str(self.workspace)}),
                    (
                        "POST",
                        "/api/ui/projects/fixture/links/batch",
                        {"task_id": "task"},
                    ),
                    ("POST", "/api/ui/tasks/fixture/desktop-queue", {"enabled": True}),
                    ("POST", "/api/ui/tasks/fixture/archive", {}),
                ):
                    blocked = await client.request(
                        method, path, json=data, headers={"Origin": self.local}
                    )
                    self.assertEqual(blocked.status_code, 403)
        async with self.client(peer="192.0.2.7") as remote:
            self.assertEqual((await remote.get("/ui")).status_code, 403)
        async with self.client(base_url=self.public) as public:
            self.assertEqual((await public.get("/ui")).status_code, 403)
            self.assertEqual((await public.get("/")).status_code, 200)
        async with self.client(base_url="http://[::1]:8376", peer="::1") as ipv6:
            self.assertEqual((await ipv6.get("/ui")).status_code, 200)
        async with self.client() as local:
            self.assertEqual(
                (await local.get("/api/ui/projects")).json()["projects"], []
            )

    async def test_panel_and_mutations_require_local_origin_and_json(self):
        async with self.client() as client:
            page = await client.get("/ui")
            self.assertEqual(page.status_code, 200)
            self.assertIn('role="tablist"', page.text)
            header = re.search(r"<header\b.*?</header>", page.text, re.S)[0]
            self.assertRegex(header, r'<button[^>]+id="open-pairing"[^>]*>配对审批')
            self.assertIn('id="pairing-count" hidden', header)
            self.assertNotRegex(page.text, r"(?i)<[^>]+\s(?:on\w+|style)\s*=")
            for view, name in (
                ("tasks", "任务总览"),
                ("projects", "项目空间"),
                ("workspaces", "工作区"),
            ):
                self.assertRegex(
                    page.text,
                    rf'id="tab-{view}" aria-controls="view-{view}" aria-selected="'
                    + ("true" if view == "tasks" else "false")
                    + rf'"[^>]*>{name}</button>',
                )
                self.assertIn(
                    f'role="tabpanel" id="view-{view}" aria-labelledby="tab-{view}"'
                    + ("" if view == "tasks" else " hidden")
                    + ">",
                    page.text,
                )
            for node in (
                "task-search",
                "task-filters",
                "batch-menu",
                "count-active",
                "count-archived",
                "count-review",
                "count-all",
                "task-list",
                "project-search",
                "candidate-search",
                "picker-dialog",
                "pairing-dialog",
                "pairing-form",
                "workspace-form",
            ):
                self.assertIn(f'id="{node}"', page.text)
            for label in (
                "归档已完成任务",
                "归档超过 3 天无活动任务",
                "子Agent",
                "删除草稿",
                "建议换新",
                "上下文过重",
            ):
                self.assertIn(label, page.text)
            self.assertIn('value="active" checked', page.text)
            policy = page.headers["Content-Security-Policy"]
            nonce = policy.split("'nonce-", 1)[1].split("'", 1)[0]
            self.assertIn(f'<script nonce="{nonce}">', page.text)
            self.assertIn(f'<style nonce="{nonce}">', page.text)
            self.assertEqual(
                re.findall(r"<script\b[^>]*>", page.text), [f'<script nonce="{nonce}">']
            )
            self.assertIn(f"style-src 'nonce-{nonce}'", policy)
            self.assertIn("frame-ancestors 'none'", policy)
            self.assertIn("form-action 'none'", policy)
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            cross_site = await client.get(
                "/api/ui/projects", headers={"Sec-Fetch-Site": "cross-site"}
            )
            self.assertEqual(cross_site.status_code, 403)

            for origin in (None, "https://other.example", "null"):
                headers = {"Origin": origin} if origin is not None else {}
                for path in (
                    "/api/ui/projects",
                    "/api/ui/projects/fixture/links/batch",
                    "/api/ui/workspaces",
                    "/api/ui/tasks/fixture/desktop-queue",
                    "/api/ui/tasks/fixture/archive",
                ):
                    error = await client.post(path, json={}, headers=headers)
                    self.assertEqual(error.status_code, 403)
            for content, media, expected in (
                (b"slug=not-json", "application/x-www-form-urlencoded", 415),
                (b"{", "application/json", 400),
                (b"[]", "application/json", 422),
                (b" " * 262145, "application/json", 413),
            ):
                error = await client.post(
                    "/api/ui/projects",
                    content=content,
                    headers={"Origin": self.local, "Content-Type": media},
                )
                self.assertEqual(error.status_code, expected)

    async def test_task_lifecycle_routes_and_rollout_size_thresholds(self):
        tasks = Tasks(self.store)
        project = Projects(self.store).create(OWNER, {"slug": "life", "name": "Life"})
        draft = tasks.create(OWNER, "draft", "draft", project="life")["task_id"]
        parent = tasks.create(OWNER, "parent", "parent")["task_id"]
        tasks.create(OWNER, "child", "child", parent_task_id=parent)
        thread = str(uuid4())
        tasks.bind(OWNER, draft, 0, thread, "bind")
        url = "/api/ui/tasks/" + draft
        project_url = "/api/ui/projects/" + project["id"]
        requests = [
            ("POST", url + "/archive", {"archived": True}),
            ("POST", url + "/pin", {"pinned": True}),
            ("DELETE", url, None),
            ("POST", "/api/ui/tasks/batch-archive", {"mode": "stale"}),
            ("POST", project_url + "/pin", {"pinned": True}),
        ]
        for peer, origin in (("203.0.113.5", self.local), ("127.0.0.1", self.public)):
            async with self.client(peer=peer, headers={"Origin": origin}) as client:
                for method, path, body in requests:
                    self.assertEqual(
                        (await client.request(method, path, json=body)).status_code, 403
                    )

        home = self.root / "codex-home"
        sessions = home / "sessions" / "2026" / "01" / "01"
        sessions.mkdir(parents=True)
        rollout = sessions / f"rollout-test-{thread}.jsonl"
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(home)}))
        self.enterContext(
            patch("bridge.rollout.decode", side_effect=AssertionError("rollout parsed"))
        )
        async with self.client(headers={"Origin": self.local}) as client:

            async def read():
                rows = (await client.get("/api/ui/tasks")).json()["tasks"]
                return next(row for row in rows if row["task_id"] == draft)

            for size, health in (
                (0, "ok"),
                (30 * 2**20 - 1, "ok"),
                (30 * 2**20, "warn"),
                (80 * 2**20, "heavy"),
            ):
                with rollout.open("wb") as f:
                    f.truncate(size)
                row = await read()
                self.assertEqual(
                    (row["context_health"], row["codex_rollout_bytes"]), (health, size)
                )
                self.assertEqual(row["codex_rollout_mb"], round(size / 2**20, 1))
            self.assertTrue(row["can_delete"])
            self.assertTrue(row["last_activity_at"])
            self.assertEqual(
                (await client.post(url + "/pin", json={"pinned": 1})).status_code, 422
            )
            self.assertEqual(
                (await client.post(url + "/pin", json={"pinned": True})).status_code,
                200,
            )
            self.assertTrue((await read())["pinned"])
            self.assertEqual(
                (
                    await client.post(project_url + "/pin", json={"pinned": True})
                ).status_code,
                200,
            )
            self.assertTrue(
                (await client.get("/api/ui/projects")).json()["projects"][0]["pinned"]
            )
            with patch("bridge.tasks.Codex", autospec=True) as codex:
                archived = await client.post(
                    url + "/archive", json={"archived": True, "archive_codex": True}
                )
                self.assertFalse(archived.json()["codex_archived"])
                codex.assert_not_called()
                with self.store.tx() as db:
                    db.execute("UPDATE bindings SET private=0 WHERE task=?", (draft,))
                archived = await client.post(
                    url + "/archive", json={"archived": True, "archive_codex": True}
                )
                self.assertTrue(archived.json()["codex_archived"])
                codex.return_value.__aenter__.return_value.archive_thread.assert_awaited_once_with(
                    thread
                )
            row = await read()
            self.assertTrue(row["archived"])
            self.assertTrue(row["archived_at"].endswith("Z"))
            await client.post(url + "/archive", json={"archived": False})
            row = await read()
            self.assertEqual((row["archived"], row["archived_at"]), (False, ""))
            self.assertEqual(
                (await client.delete("/api/ui/tasks/" + parent)).status_code, 409
            )
            self.assertEqual((await client.delete(url)).status_code, 204)
            self.assertEqual((await client.get(project_url)).json()["tasks"], [])
            with self.store.tx(False) as db:
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_batch_archive_skips_live_work_and_limits_to_project(self):
        project = Projects(self.store).create(OWNER, {"slug": "batch", "name": "Batch"})
        tasks = Tasks(self.store)
        names = (
            "done",
            "stale",
            "active",
            "conflict",
            "queued",
            "running",
            "recent",
            "other",
        )
        ids = {
            name: tasks.create(
                OWNER, name, name, project="batch" if name != "other" else None
            )["task_id"]
            for name in names
        }
        runs = Runs(self.store)
        runs.dispatch(OWNER, ids["running"], 0, 0, "go", "plan", 0)
        runs.claim_all()
        runs.dispatch(OWNER, ids["queued"], 0, 0, "later", "plan", 0)
        with self.store.tx() as db:
            db.execute(
                "UPDATE tasks SET phase='complete' WHERE name IN ('done','other')"
            )
            for state in ("active", "conflict"):
                db.execute(
                    "UPDATE tasks SET worktree_state=? WHERE id=?", (state, ids[state])
                )
            db.execute(
                "UPDATE events SET at='2020-01-01T00:00:00Z' WHERE task!=?",
                (ids["recent"],),
            )
        async with self.client(headers={"Origin": self.local}) as client:
            for mode, expected in (
                ("completed", ["done"]),
                ("stale", ["stale"]),
                ("stale", []),
            ):
                response = await client.post(
                    "/api/ui/tasks/batch-archive",
                    json={"mode": mode, "project_id": project["id"]},
                )
                self.assertEqual(
                    response.json(),
                    {
                        "task_ids": [ids[key] for key in expected],
                        "archived_count": len(expected),
                    },
                )
            for name in ("done", "active", "conflict", "queued", "running"):
                response = await client.delete("/api/ui/tasks/" + ids[name])
                self.assertEqual(response.status_code, 409)
                self.assertEqual(
                    response.json()["message"], "仅可删除未执行过的空草稿任务"
                )

    async def test_archive_from_panel_and_mcp_checks_binding_and_active_run(self):
        tasks, runs = Tasks(self.store), Runs(self.store)
        task = tasks.create(OWNER, "单次", "create", auto_archive=True)["task_id"]
        mcp = create(self.store)
        tool = next(
            t for t in await mcp.list_tools() if t.name == "archive_task_thread"
        )
        self.assertFalse(tool.annotations.destructiveHint)
        self.assertFalse(tool.annotations.readOnlyHint)
        endpoint = f"/api/ui/tasks/{task}/archive-thread"
        args = {"task_id": task}
        with patch("bridge.tasks.Codex", autospec=True) as adapter:
            rpc = adapter.return_value.__aenter__.return_value.archive_thread
            async with self.client(headers={"Origin": self.local}) as client:
                (row,) = (await client.get("/api/ui/tasks")).json()["tasks"]
                self.assertIs(row["auto_archive"], True)
                self.assertEqual((await client.post(endpoint)).status_code, 409)
                with self.assertRaisesRegex(ToolError, '"code": "conflict"'):
                    await mcp.call_tool("archive_task_thread", args)
                tasks.bind(OWNER, task, 0, "desktop", "bind")
                run = runs.dispatch(OWNER, task, 0, 1, "dispatch", "go", 0)["run_id"]
                (active,) = runs.claim_all()
                self.assertEqual(active["id"], run)
                response = await client.post(endpoint)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json()["error"], "busy")
                with self.assertRaisesRegex(ToolError, '"code": "busy"'):
                    await mcp.call_tool("archive_task_thread", args)
                adapter.assert_not_called()
                with self.store.tx() as db:
                    runs.finish(db, active, "cancelled", {})
                self.assertEqual(
                    (await client.post(endpoint)).json(), {**args, "archived": True}
                )
                rpc.assert_awaited_once_with("desktop")
                rpc.reset_mock()
                await mcp.call_tool("archive_task_thread", args)
                rpc.assert_awaited_once_with("desktop")

    async def test_run_queued_during_manual_archive_waits_for_rpc(self):
        tasks, runs = Tasks(self.store), Runs(self.store)
        task = tasks.create(OWNER, "history", "create")["task_id"]
        tasks.bind(OWNER, task, 0, "desktop", "bind")

        async def archive(thread):
            self.assertEqual(thread, "desktop")
            runs.dispatch(OWNER, task, 0, 1, "dispatch", "go", 0)
            self.assertEqual(runs.claim_all(), [])
            raise ConnectionError()

        with patch("bridge.tasks.Codex", autospec=True) as adapter:
            adapter.return_value.__aenter__.return_value.archive_thread.side_effect = (
                archive
            )
            async with self.client(headers={"Origin": self.local}) as client:
                response = await client.post(f"/api/ui/tasks/{task}/archive-thread")
                self.assertEqual(response.status_code, 503)
        (active,) = runs.claim_all()
        self.assertEqual(active["task"], task)

    async def test_task_prompts_require_loopback_and_respect_project_membership(self):
        tasks, projects = Tasks(self.store), Projects(self.store)
        task = tasks.create(OWNER, "定位会话", "locate")["task_id"]
        tasks.grant(task, "test:other", {DESKTOP_QUEUE})
        endpoint = f"/api/ui/tasks/{task}/prompts"
        first = projects.create(OWNER, {"slug": "a", "name": "A 项目"})
        second = projects.create(
            OWNER, {"slug": "b", "name": "B 项目", "key_docs": ["b-only-doc"]}
        )
        async with self.client(headers={"Origin": self.local}) as client:
            result = await client.get(endpoint)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(set(result.json()), {"gemini_handoff", "executor_handoff"})
            for prompt in result.json().values():
                self.assertIn("任务「定位会话」", prompt)
                self.assertIn("最新 Plan：暂无", prompt)
                self.assertIn("最近 Run：暂无", prompt)
                self.assertIn("desktop_queue：已关闭", prompt)
                self.assertNotIn("项目「", prompt)
            self.assertEqual(
                (
                    await client.get(endpoint, params={"project": second["id"]})
                ).status_code,
                404,
            )
            self.assertEqual(
                (await client.get("/api/ui/tasks/missing/prompts")).status_code, 404
            )
            projects.add_task(OWNER, second["id"], task)
            projects.add_task(OWNER, first["id"], task)
            default = (await client.get(endpoint)).json()["gemini_handoff"]
            self.assertIn("项目「A 项目」- 任务「定位会话」", default)
            selected = await client.get(endpoint, params={"project": second["id"]})
            self.assertEqual(selected.status_code, 200, selected.text)
            self.assertIn(
                "项目「B 项目」- 任务「定位会话」", selected.json()["gemini_handoff"]
            )
            self.assertIn("b-only-doc", selected.json()["gemini_handoff"])
            self.assertNotIn("b-only-doc", default)

        for settings in (
            {"base_url": self.public},
            {"peer": "192.0.2.7"},
            {"headers": {"Origin": "https://other.example"}},
            {"headers": {"Sec-Fetch-Site": "cross-site"}},
        ):
            async with self.client(**settings) as client:
                result = await client.get(endpoint)
                self.assertEqual(result.status_code, 403)
                self.assertEqual(result.json()["error"], "local_only")

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for the UI filter")
    async def test_task_search_matches_name_ids_and_project_with_combined_filters(self):
        async with self.client() as client:
            page = await client.get("/ui")
        script = re.search(r'<script nonce="[^"]+">(.*?)</script>', page.text, re.S)[1]
        harness = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const element = {querySelectorAll: () => [], addEventListener() {}};
const sandbox = {
  document: {getElementById: () => element, querySelectorAll: () => [], addEventListener() {}},
  window: {addEventListener() {}}, setInterval() {}, fetch: () => new Promise(() => {}),
};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), sandbox);
const rows = [
  {name: '新任务 ALPHA', task_id: 'task-fox', thread_id: 'thread-lion', projects: [], desktop_queue: true},
  {name: '旧任务 beta', task_id: 'task-wolf', thread_id: null,
   projects: [{slug: 'shared', name: '发布准备'}], desktop_queue: false},
];
const ids = (filter, search) => Array.from(sandbox.filteredTasks(rows, filter, search), row => row.task_id);
assert.deepEqual(ids('all', ''), ['task-fox', 'task-wolf']);
for (const query of ['新任务', ' alpha ', 'TASK-FOX', 'THREAD-LION', 'alpha lion']) {
  assert.deepEqual(ids('all', query), ['task-fox']);
}
assert.deepEqual(ids('all', '发布准备'), ['task-wolf']);
rows[0].archived = true;
rows[1].phase = 'review';
assert.deepEqual(ids('active', ''), ['task-wolf']);
assert.deepEqual(ids('archived', 'lion'), ['task-fox']);
assert.deepEqual(ids('review', ''), ['task-wolf']);
rows[0].parent_task_id = 'task-wolf';
rows[0].session_name = '棋盘主开发';
rows[0].codex_title = 'Codex 开发笔记';
rows[0].source_chat = '@原型图';
for (const query of ['棋盘', '开发笔记', '@原型图']) {
  assert.deepEqual(ids('all', query), ['task-fox']);
}
assert.deepEqual(Array.from(sandbox.taskChildren(rows).get('task-wolf'), row => row.task_id), ['task-fox']);
const storage = new Map();
sandbox.localStorage = {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)};
sandbox.document.createElement = () => ({
  dataset: {}, children: [], attrs: {}, append(...children) { this.children.push(...children); },
  setAttribute(k, v) {this.attrs[k] = v;}, addEventListener(k, v) { this[k] = v; }
});
sandbox.drawTasks = () => {};
sandbox.taskRow = (task, toggle, nested) => ({id: task.task_id, toggle, nested});
rows[0].projects = rows[1].projects;
rows[0].session_role = 'subagent';
rows[0].archived = false;
sandbox.rows = rows;
vm.runInNewContext("state.tasks=rows; state.projects=[{slug:'shared',id:'p',name:'Shared'}, {slug:'empty',id:'e',name:'Empty'}]", sandbox);
const tree = () => sandbox.treeRows(rows, 'active', '');
let output = tree();
const groupToggle = result => result.children[0].children[0].children[0];
assert.equal(groupToggle(output[0]).attrs['aria-expanded'], 'true');
assert.equal(groupToggle(output[2]).attrs['aria-expanded'], 'false');
assert.equal(output[1].id, 'task-wolf');
assert.equal(output[1].toggle.textContent, '+ 1 子Agent');
output[1].toggle.click();
assert.equal(storage.get('task-tree:project/p/task-wolf'), 'open');
output = tree();
assert.equal(output[1].toggle.textContent, '- 1 子Agent');
assert.equal(output[2].id, 'task-fox');
assert.equal(output[2].nested, true);
groupToggle(output[0]).click();
assert.equal(tree().length, 2);
"""
        result = subprocess.run(
            ["node", "-e", harness],
            input=script,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    async def test_task_session_patch_requires_direct_same_origin_and_updates_lists(
        self,
    ):
        tasks = Tasks(self.store)
        parent = tasks.create(OWNER, "棋盘任务", "parent")["task_id"]
        child = tasks.create(OWNER, "美术任务", "child")["task_id"]
        tasks.bind(OWNER, child, 0, "art-thread", "bind")
        codex = self.root / "codex"
        codex.mkdir()
        (codex / "session_index.jsonl").write_text(
            json.dumps({"id": "art-thread", "thread_name": "Codex 美术验收"}) + "\n"
        )
        endpoint = f"/api/ui/tasks/{child}/session"
        data = {
            "session_name": "美术主会话",
            "source_chat": "@宝石原型图",
            "session_role": "subagent",
            "parent_task_id": parent,
        }
        for headers, peer, base in (
            ({}, "127.0.0.1", self.local),
            ({"Origin": self.public}, "127.0.0.1", self.local),
            (
                {"Origin": self.local, "Sec-Fetch-Site": "cross-site"},
                "127.0.0.1",
                self.local,
            ),
            (
                {"Origin": self.local, "X-Forwarded-Host": "bridge.example"},
                "127.0.0.1",
                self.local,
            ),
            ({"Origin": self.local}, "192.0.2.8", self.local),
            ({"Origin": self.public}, "127.0.0.1", self.public),
        ):
            async with self.client(headers=headers, peer=peer, base_url=base) as client:
                self.assertEqual(
                    (await client.patch(endpoint, json=data)).status_code, 403
                )
        self.assertEqual(tasks.get(OWNER, child)["session_name"], "")
        with patch.dict("os.environ", {"CODEX_HOME": str(codex)}):
            async with self.client(headers={"Origin": self.local}) as client:
                self.assertEqual(
                    (
                        await client.post("/api/ui/projects", json={"task_id": parent})
                    ).status_code,
                    201,
                )
                changed = await client.patch(endpoint, json=data)
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertEqual(
                    changed.json(),
                    {"task_id": child, **data, "codex_title": "Codex 美术验收"},
                )
                newest = (await client.get("/api/ui/tasks")).json()["tasks"][0]
                for key, value in changed.json().items():
                    self.assertEqual(newest[key], value)
                (project,) = newest["projects"]
                detail = (
                    await client.get(f"/api/ui/projects/{project['slug']}")
                ).json()
                child_row = next(
                    task for task in detail["tasks"] if task["task_id"] == child
                )
                self.assertEqual(child_row["parent_task_id"], parent)
                self.assertEqual(child_row["codex_title"], "Codex 美术验收")
                invalid = await client.patch(endpoint, json={"session_role": "unknown"})
                self.assertEqual(invalid.status_code, 422)
                cleared = await client.patch(
                    endpoint, json={"parent_task_id": "", "source_chat": ""}
                )
                self.assertEqual(cleared.json()["parent_task_id"], "")
                self.assertEqual(cleared.json()["source_chat"], "")

    async def test_task_overview_lists_newest_first_and_memberships_from_task_links(
        self,
    ):
        tasks = Tasks(self.store)
        old = tasks.create(OWNER, "旧任务", "old")["task_id"]
        new = tasks.create(OWNER, "新任务", "new")["task_id"]
        tasks.bind(OWNER, new, 0, "new-thread", "bind")

        async with self.client(headers={"Origin": self.local}) as client:
            for slug, name, kind, target in (
                ("zulu", "Zulu", "task", old),
                ("alpha", "Alpha", "task", old),
                ("session", "Session only", "codex", "new-thread"),
            ):
                project = await client.post(
                    "/api/ui/projects", json={"slug": slug, "name": name}
                )
                self.assertEqual(project.status_code, 201)
                response = await client.post(
                    f"/api/ui/projects/{slug}/links",
                    json={"kind": kind, "target_id": target},
                )
                self.assertEqual(response.status_code, 201)
            newest, older = (await client.get("/api/ui/tasks")).json()["tasks"]
            self.assertEqual(
                (newest["task_id"], newest["thread_id"], newest["projects"]),
                (new, "new-thread", []),
            )
            self.assertEqual(older["task_id"], old)
            self.assertEqual(
                older["projects"],
                [{"slug": "alpha", "name": "Alpha"}, {"slug": "zulu", "name": "Zulu"}],
            )

    async def test_inline_task_conversion_and_assignment_are_atomic_and_retryable(self):
        settings = replace(self.store.settings, agy=("agy", "acp", "--sandbox"))
        store = Store(settings)
        app = make_app(self.mcp, settings, store=store)
        tasks = Tasks(store)
        codex = tasks.create(OWNER, "Codex 任务", "codex")["task_id"]
        tasks.bind(OWNER, codex, 0, "historical-thread", "first")
        tasks.bind(OWNER, codex, 1, "current-thread", "second")
        agy = tasks.create(OWNER, "AGY 任务", "agy", executor="agy")["task_id"]
        tasks.bind(
            OWNER, agy, 0, binding_ref("fixture-session"), "agy-bind", executor="agy"
        )
        unbound = tasks.create(OWNER, "未绑定任务", "unbound")["task_id"]

        async with self.client(app=app, headers={"Origin": self.local}) as client:
            projects = "/api/ui/projects"
            missing = await client.post(projects, json={"task_id": "missing"})
            self.assertEqual(missing.status_code, 404)
            self.assertEqual((await client.get(projects)).json()["projects"], [])

            responses = await asyncio.gather(
                *(client.post(projects, json={"task_id": codex}) for _ in range(2))
            )
            self.assertEqual(
                sorted(reply.status_code for reply in responses), [200, 201]
            )
            project = responses[0].json()
            self.assertEqual(project["id"], responses[1].json()["id"])
            self.assertEqual(project["name"], "Codex 任务")
            base = f"{projects}/{project['slug']}/links"
            entries = (await client.get(base)).json()["links"]
            self.assertEqual(
                {(row["kind"], row["target_id"]) for row in entries},
                {("task", codex), ("codex", "current-thread")},
            )

            external = await client.post(base + "/batch", json={"task_id": agy})
            self.assertEqual(external.status_code, 201, external.text)
            self.assertEqual(
                {(row["kind"], row["target_id"]) for row in external.json()["links"]},
                {("task", agy), ("agy", "fixture-session")},
            )
            retry = await client.post(base + "/batch", json={"task_id": agy})
            self.assertEqual(retry.json()["links"], [])
            no_thread = await client.post(base + "/batch", json={"task_id": unbound})
            self.assertEqual(
                [(row["kind"], row["target_id"]) for row in no_thread.json()["links"]],
                [("task", unbound)],
            )

            listing = (await client.get("/api/ui/tasks")).json()["tasks"]
            for row in listing:
                self.assertEqual(
                    row["projects"],
                    [{"slug": project["slug"], "name": project["name"]}],
                )
            removed = await client.delete(
                base + "/" + next(row["id"] for row in entries if row["kind"] == "task")
            )
            self.assertEqual(removed.status_code, 204)
            listing = (await client.get("/api/ui/tasks")).json()["tasks"]
            self.assertEqual(
                next(row["projects"] for row in listing if row["task_id"] == codex), []
            )

    async def test_workspace_api_updates_existing_http_tool_routes(self):
        settings = self.store.settings
        root = settings.workspace.parent
        config, extra = root / "configured", root / "candidate"
        state_child = settings.state / "private"
        for directory in (config, extra, state_child):
            directory.mkdir()
        alias = root / "workspace-alias"
        alias.symlink_to(extra)
        state_alias = root / "state-alias"
        state_alias.symlink_to(settings.state)
        (extra / "result.txt").write_text("dynamic workspace\n")
        store = Store(replace(settings, extra_workspaces=(config,)))
        mcp = create(store, remote=True)
        app = make_app(mcp, store.settings, store=store)
        tasks = Tasks(store)
        actor = settings.web_owner
        task = tasks.create(actor, "dynamic workspace", "create")["task_id"]
        issuer = LocalIssuer(settings)
        with issuer.transaction() as db:
            token = issuer.issue(db, "workspaces-test").access_token
        thread = {"id": "candidate-thread", "cwd": str(extra), "updatedAt": 10}

        async def rpc(_, method, params):
            if method == "thread/list":
                return {
                    "data": [
                        thread,
                        thread,
                        *[
                            {"id": "other", "cwd": str(path)}
                            for path in (
                                settings.workspace,
                                config,
                                settings.state,
                                state_child,
                                alias,
                                "/",
                            )
                        ],
                    ]
                }
            self.assertEqual(
                (method, params["threadId"]), ("thread/read", thread["id"])
            )
            return {"thread": thread}

        async def enter(adapter):
            return adapter

        async with (
            mcp.session_manager.run(),
            self.client(app=app, headers={"Origin": self.local}) as panel,
            self.client(
                app=app,
                base_url=self.public,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": "Bearer " + token,
                    "X-Forwarded-Proto": "https",
                },
            ) as public,
        ):

            async def tool(name, args, error=None):
                response = await public.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                result = response.json()["result"]
                self.assertEqual(result["isError"], error is not None, result)
                data = json.loads(
                    result["content"][0]["text"].removeprefix(
                        f"Error executing tool {name}: "
                    )
                )
                if error:
                    self.assertEqual(data["code"], error)
                return data

            with (
                patch.object(Codex, "__aenter__", autospec=True, side_effect=enter),
                patch.object(Codex, "__aexit__", return_value=None),
                patch.object(Codex, "call", autospec=True, side_effect=rpc),
            ):
                listing = (await panel.get("/api/ui/workspaces")).json()
                self.assertEqual(
                    listing["workspaces"],
                    [
                        {
                            "path": str(settings.workspace),
                            "source": "primary",
                            "mode": "rw",
                            "removable": False,
                        },
                        {
                            "path": str(config),
                            "source": "config",
                            "mode": "rw",
                            "removable": False,
                        },
                    ],
                )
                self.assertEqual(listing["candidates"], [str(extra)])
                for path in (
                    "/",
                    settings.state,
                    state_child,
                    root,
                    state_alias,
                    extra / "missing",
                    extra / "result.txt",
                    "relative",
                ):
                    with self.subTest(path=path):
                        reply = await panel.post(
                            "/api/ui/workspaces", json={"path": str(path)}
                        )
                        self.assertEqual(reply.status_code, 422, reply.text)
                for path in (settings.workspace, config):
                    reply = await panel.request(
                        "DELETE", "/api/ui/workspaces", json={"path": str(path)}
                    )
                    self.assertEqual(reply.status_code, 409, reply.text)

                bind = {
                    "task_id": task,
                    "binding_version": 0,
                    "thread_id": thread["id"],
                    "request_key": "bind",
                }
                browse = {"task_id": task, "workspace": str(extra)}
                await tool("workspace_list", browse, "unavailable")
                await tool("bind_codex_thread", bind, "workspace_mismatch")
                self.assertNotIn(
                    thread["id"],
                    [
                        row["thread_id"]
                        for row in (await tool("list_codex_threads", {}))["threads"]
                    ],
                )

                reply = await panel.post(
                    "/api/ui/workspaces", json={"path": str(alias)}
                )
                self.assertEqual(reply.status_code, 201, reply.text)
                self.assertEqual(
                    reply.json(),
                    {
                        "path": str(extra),
                        "source": "custom",
                        "mode": "rw",
                        "removable": True,
                    },
                )
                reply = await panel.post(
                    "/api/ui/workspaces", json={"path": str(extra)}
                )
                self.assertEqual(reply.status_code, 201, reply.text)
                listing = (await panel.get("/api/ui/workspaces")).json()
                self.assertEqual(len(listing["workspaces"]), 3)
                self.assertEqual(listing["candidates"], [])
                self.assertEqual(
                    [
                        row["path"]
                        for row in (await tool("workspace_list", browse))["entries"]
                    ],
                    ["result.txt"],
                )
                self.assertEqual(
                    (await tool("bind_codex_thread", bind))["binding_version"], 1
                )
                recent = (await tool("list_codex_threads", {}))["threads"]
                self.assertEqual(
                    (
                        recent[0]["thread_id"],
                        recent[0]["workspace"],
                        recent[0]["task_id"],
                    ),
                    (thread["id"], str(extra), task),
                )

                reply = await panel.request(
                    "DELETE", "/api/ui/workspaces", json={"path": str(extra)}
                )
                self.assertEqual(reply.status_code, 204, reply.text)
                listing = (await panel.get("/api/ui/workspaces")).json()
                self.assertEqual(
                    [row["path"] for row in listing["workspaces"]],
                    [str(settings.workspace), str(config)],
                )
                self.assertEqual(listing["candidates"], [str(extra)])
                await tool("workspace_list", browse, "unavailable")
                await tool(
                    "bind_codex_thread",
                    {**bind, "binding_version": 1, "request_key": "again"},
                    "workspace_mismatch",
                )
                self.assertNotIn(
                    thread["id"],
                    [
                        row["thread_id"]
                        for row in (await tool("list_codex_threads", {}))["threads"]
                    ],
                )

    async def test_desktop_queue_toggle_keeps_other_permissions_and_uses_paired_owner(
        self,
    ):
        tasks = Tasks(self.store)
        actor = self.store.settings.web_owner
        task = tasks.create(OWNER, "配对任务", "queue")["task_id"]
        tasks.bind(actor, task, 0, "bound-thread", "bind")
        tasks.grant(
            task, actor, ["read", "history", "private_history", "execute", "memory"]
        )
        tasks.grant(task, "other", [DESKTOP_QUEUE])

        def grants():
            with self.store.tx(False) as db:
                perms = {
                    tuple(row)
                    for row in db.execute(
                        "SELECT actor,permission FROM grants WHERE task=?", (task,)
                    )
                }
                generation = db.execute(
                    "SELECT generation FROM grant_versions WHERE task=? AND actor=?",
                    (task, actor),
                ).fetchone()[0]
            return perms, generation

        original, generation = grants()
        path = f"/api/ui/tasks/{task}/desktop-queue"
        async with self.client(headers={"Origin": self.local}) as client:
            (row,) = (await client.get("/api/ui/tasks")).json()["tasks"]
            self.assertEqual(
                (row["task_id"], row["thread_id"], row["desktop_queue_owner"]),
                (task, "bound-thread", actor),
            )
            self.assertIs(row["desktop_queue"], False)
            invalid = await client.post(path, json={"enabled": "false"})
            self.assertEqual(invalid.status_code, 422)
            invalid = await client.post(path, json={"enabled": True, "actor": "other"})
            self.assertEqual(invalid.status_code, 422)
            for enabled in (True, True, False):
                reply = await client.post(path, json={"enabled": enabled})
                self.assertEqual(reply.status_code, 200, reply.text)
                self.assertIs(reply.json()["desktop_queue"], enabled)
                (row,) = (await client.get("/api/ui/tasks")).json()["tasks"]
                self.assertIs(row["desktop_queue"], enabled)
                expected = original | ({(actor, DESKTOP_QUEUE)} if enabled else set())
                self.assertEqual(
                    grants(), (expected, generation + (1 if enabled else 2))
                )

    async def test_queue_toggle_resolves_external_owner_or_local_owner_without_oauth(
        self,
    ):
        settings = self.store.settings
        creator = "remote:test:creator"
        external = Store(replace(settings, oauth={"creators": [creator]}))
        tasks = Tasks(external)
        local_task = tasks.create(OWNER, "本机建立", "local-task")["task_id"]
        remote_task = tasks.create(creator, "配对建立", "remote-task")["task_id"]
        self.assertEqual(
            tasks.set_desktop_queue(local_task, True)["desktop_queue_owner"], creator
        )
        multi = Store(
            replace(settings, oauth={"creators": ["another-creator", creator]})
        )
        self.assertEqual(
            Tasks(multi).set_desktop_queue(remote_task, True)["desktop_queue_owner"],
            creator,
        )
        self.assertIsNone(
            next(
                row
                for row in Tasks(multi).desktop_queue_tasks()
                if row["task_id"] == local_task
            )["desktop_queue_owner"]
        )
        local = Store(replace(settings, oauth={}))
        app = make_app(None, local.settings, store=local)
        async with self.client(app=app, headers={"Origin": self.local}) as client:
            path = f"/api/ui/tasks/{local_task}/desktop-queue"
            self.assertEqual((await client.get("/ui")).status_code, 200)
            self.assertEqual((await client.post("/mcp", json={})).status_code, 404)
            reply = await client.post(path, json={"enabled": True})
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()["desktop_queue_owner"], OWNER)
            with local.tx(False) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT permission FROM grants WHERE task=? AND actor=?",
                        (local_task, OWNER),
                    ).fetchone()[0],
                    DESKTOP_QUEUE,
                )

    async def test_queue_toggle_controls_default_grants_and_blocks_later_binding(self):
        settings = replace(
            self.store.settings,
            default_desktop_queue=True,
            codex_desktop_cli=str(self.root / "codex"),
        )
        store = Store(settings)
        tasks = Tasks(store)
        owner = settings.web_owner
        task = tasks.create(OWNER, "本机任务", "create")["task_id"]
        blocked = Tasks(self.store).create(OWNER, "旧任务", "old")["task_id"]
        thread, blocked_thread = str(uuid4()), str(uuid4())
        app = make_app(create(store, remote=True), settings, store=store)

        async with self.client(app=app, headers={"Origin": self.local}) as client:

            async def switch(task_id, enabled):
                reply = await client.post(
                    f"/api/ui/tasks/{task_id}/desktop-queue", json={"enabled": enabled}
                )
                self.assertEqual(reply.status_code, 200, reply.text)
                rows = (await client.get("/api/ui/tasks")).json()["tasks"]
                row = next(row for row in rows if row["task_id"] == task_id)
                self.assertIs(row["desktop_queue"], enabled)
                return row

            rows = (await client.get("/api/ui/tasks")).json()["tasks"]
            self.assertTrue(
                next(row for row in rows if row["task_id"] == task)["desktop_queue"]
            )
            await switch(blocked, False)
            tasks = Tasks(Store(settings))
            tasks.bind(owner, blocked, 0, blocked_thread, "blocked-bind")
            tasks.bind(owner, task, 0, thread, "bind")
            self.assertEqual(
                set((await switch(task, False))["desktop_queue_actors"]), {OWNER, owner}
            )
            self.assertEqual(tasks.create(OWNER, "本机任务", "create")["task_id"], task)
            tasks.bind(owner, task, 1, thread, "bind-again")
            with store.tx(False) as db:
                for task_id, thread_id in ((task, thread), (blocked, blocked_thread)):
                    for actor in (OWNER, owner):
                        with self.assertRaisesRegex(Fault, "unavailable"):
                            Runs(store).require_delivery(
                                db, actor, task_id, "codex", thread_id, DESKTOP_QUEUE
                            )
            await switch(task, True)
            with store.tx(False) as db:
                for actor in (OWNER, owner):
                    Runs(store).require_delivery(
                        db, actor, task, "codex", thread, DESKTOP_QUEUE
                    )

    async def test_full_project_edit_flow_and_local_discovery(self):
        task = Tasks(self.store).create(OWNER, "查找任务", "fixture")["task_id"]
        origin = {"Origin": self.local}
        with (
            patch(
                "bridge.projects_ui.History.list_threads", new_callable=AsyncMock
            ) as threads,
            patch(
                "bridge.projects_ui.Tasks.list_agy_sessions", new_callable=AsyncMock
            ) as sessions,
        ):
            threads.return_value = {
                "threads": [
                    {"thread_id": "fixture-codex", "title": "快照样例", "task_id": task}
                ]
            }
            sessions.return_value = {
                "sessions": [{"session_id": "fixture-acp", "title": "审阅样例"}]
            }
            async with self.client(headers=origin) as client:
                matched = (
                    await client.get("/api/ui/discovery/task", params={"q": "查找"})
                ).json()
                self.assertEqual(matched["items"][0]["target_id"], task)
                target = (await client.get("/api/ui/discovery/codex")).json()
                self.assertEqual(target["items"][0]["target_id"], "fixture-codex")
                acp = (await client.get("/api/ui/discovery/agy")).json()
                self.assertEqual(acp["items"][0]["target_id"], "fixture-acp")

                response = await client.post(
                    "/api/ui/projects", json={"slug": "fixture", "name": "联调项目"}
                )
                self.assertEqual(response.status_code, 201, response.text)
                project = response.json()["id"]
                base = "/api/ui/projects/" + project
                response = await client.patch(
                    base,
                    json={"key_docs": ["doc-2"], "memory_tag": "fixture-tag"},
                )
                self.assertEqual(response.json()["name"], "联调项目")
                self.assertEqual(response.json()["key_docs"], ["doc-2"])

                links = [
                    {"kind": "task", "target_id": task},
                    {"kind": "codex", "target_id": "fixture-codex"},
                    {"kind": "agy", "target_id": "fixture-acp"},
                ]
                response = await client.post(
                    base + "/links/batch", json={"links": links}
                )
                self.assertEqual(response.status_code, 201, response.text)
                self.assertEqual(len(response.json()["links"]), 3)
                retry = await client.post(base + "/links/batch", json={"links": links})
                self.assertEqual(retry.json()["links"], [])
                no_partial = await client.post(
                    base + "/links/batch",
                    json={
                        "links": [
                            {"kind": "codex", "target_id": "rollback"},
                            {"kind": "task", "target_id": "nonexistent"},
                        ]
                    },
                )
                self.assertEqual(no_partial.status_code, 404)
                self.assertEqual(
                    len((await client.get(base + "/links")).json()["links"]), 3
                )

                response = await client.post(
                    base + "/links",
                    json={
                        "kind": "gemini",
                        "label": "Web 对话",
                        "url": "https://example.test/chat",
                    },
                )
                self.assertEqual(response.status_code, 201, response.text)
                gemini = response.json()["id"]
                response = await client.patch(
                    base + "/links/" + gemini, json={"role": "验收"}
                )
                self.assertEqual(response.json()["role"], "验收")
                prompts = (await client.get(base + "/prompts")).json()
                for prompt in prompts.values():
                    self.assertIn("get_project_context('fixture')", prompt)
                    self.assertIn(task, prompt)
                    self.assertIn("doc-2", prompt)
                self.assertEqual(
                    (await client.delete(base + "/links/" + gemini)).status_code, 204
                )
                self.assertEqual((await client.delete(base)).status_code, 204)
                self.assertEqual((await client.get(base)).status_code, 404)
                self.assertEqual(
                    (await client.get("/api/ui/projects")).json()["projects"], []
                )

        threads.assert_awaited_once_with(OWNER, 100)
        sessions.assert_awaited_once_with(OWNER, 100)

    async def test_external_oauth_mode_uses_the_same_guard_and_raw_peer(self):
        store, mcp, app = self.server("external")
        async with self.client(app=app) as client:
            self.assertEqual((await client.get("/ui")).status_code, 200)
            pending = await client.get("/api/ui/oauth/pending")
            self.assertEqual(pending.json(), {"oauth_mode": "external", "pending": []})
            approval = await client.post(
                "/api/ui/oauth/approve",
                json={"reference": "sample"},
                headers={"Origin": self.local},
            )
            self.assertEqual(approval.status_code, 400)
            self.assertFalse((store.settings.state / "oauth.sqlite").exists())
            blocked = await client.get(
                "/api/ui/projects", headers={"X-Forwarded-For": "127.0.0.1"}
            )
            self.assertEqual(blocked.status_code, 403)
        with patch("bridge.web_entry.uvicorn.run") as start:
            run_http(mcp, store)
            self.assertIs(start.call_args.kwargs["proxy_headers"], False)
            self.assertEqual(start.call_args.kwargs["host"], "127.0.0.1")

    async def test_paired_mcp_can_read_project_context_over_the_public_route(self):
        task = Tasks(self.store).create(OWNER, "授权的合成任务", "read")["task_id"]
        Tasks(self.store).grant(task, self.store.settings.web_owner, ["read"])
        async with self.client(headers={"Origin": self.local}) as client:
            project = (
                await client.post(
                    "/api/ui/projects", json={"slug": "shared", "name": "合成共享组"}
                )
            ).json()["id"]
            response = await client.post(
                f"/api/ui/projects/{project}/links",
                json={"kind": "task", "target_id": task},
            )
            self.assertEqual(response.status_code, 201)
        issuer = LocalIssuer(self.store.settings)
        with issuer.transaction() as db:
            token = issuer.issue(db, "project-client").access_token
        headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
            "X-Forwarded-Proto": "https",
        }
        async with (
            self.mcp.session_manager.run(),
            self.client(base_url=self.public, headers=headers) as client,
        ):
            response = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "get_project_context",
                        "arguments": {"project": "shared"},
                    },
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()["result"]
            self.assertFalse(result["isError"])
            context = json.loads(result["content"][0]["text"])
            self.assertEqual(context["tasks"][0]["task_id"], task)
            self.assertEqual(context["memory_status"], "unavailable")
            self.assertEqual((await client.get("/api/ui/projects")).status_code, 403)
