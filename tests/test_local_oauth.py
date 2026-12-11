import base64
import hashlib
import html
import io
import json
import re
import secrets
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from PIL import Image

from bridge.attachments import Attachments
from bridge.codex import Codex, RpcError
from bridge.config import Settings
from bridge.domain import OWNER
from bridge.local_oauth import LocalIssuer
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.web_entry import RunEvents, make_app


class LocalOAuth(unittest.IsolatedAsyncioTestCase):
    origin = "https://example.org"
    resource = origin + "/mcp"
    callback = "https://oauth-redirect.googleusercontent.com/r/bridge-test"

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.workspace = root / "work"
        self.workspace.mkdir()
        cfg = Settings(
            self.workspace,
            root / "state",
            oauth={
                "issuer": self.origin,
                "resource": self.resource,
                "mode": "local",
            },
        )
        self.store = Store(cfg)
        mcp = create(self.store, True)
        self.issuer = LocalIssuer(cfg)
        app = make_app(mcp, cfg)
        self.mcp = mcp
        self.web = await self.enterAsyncContext(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=self.origin
            )
        )
        self.meta = {
            "redirect_uris": [self.callback],
            "token_endpoint_auth_method": "client_secret_post",
        }
        self.verifier = secrets.token_urlsafe(48)
        self.challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )

    async def call(self, token, name, args):
        return await self.web.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": {"name": name, "arguments": args},
            },
            headers={
                "accept": "application/json, text/event-stream",
                "authorization": "Bearer " + token,
            },
        )

    async def test_stateless_paired_owner_workspace_roundtrip_without_task(self):
        with self.issuer.transaction() as db:
            token = self.issuer.issue(db, "mobile-test").access_token
        async with self.mcp.session_manager.run():
            get = await self.web.get(
                "/mcp",
                headers={
                    "accept": "text/event-stream",
                    "authorization": "Bearer " + token,
                },
            )
            self.assertEqual((get.status_code, get.headers["allow"]), (405, "POST"))

            async def tool(name, arguments):
                reply = await self.call(token, name, arguments)
                self.assertEqual(reply.status_code, 200)
                result = reply.json()["result"]
                self.assertFalse(result["isError"], result)
                return json.loads(result["content"][0]["text"])

            await tool(
                "workspace_write_file", {"path": "docs/notes.md", "content": "draft"}
            )
            await tool(
                "workspace_edit_file",
                {
                    "path": "docs/notes.md",
                    "edits": [{"target": "draft", "replacement": "approved"}],
                },
            )
            self.assertEqual(
                (await tool("workspace_read", {"path": "docs/notes.md"}))["text"],
                "approved",
            )
            self.assertIn(
                "docs/notes.md", (await tool("workspace_inspect", {}))["tree"]
            )
            self.store.set_workspace_mode(self.store.settings.workspace, "ro")
            rejected = await self.call(
                token, "workspace_write_file", {"path": "blocked.md", "content": "x"}
            )
            self.assertIn("workspace_read_only", rejected.text)
            self.assertFalse((self.workspace / "blocked.md").exists())

    async def test_paired_owner_binds_codex_and_reads_private_history(self):
        with self.issuer.transaction() as db:
            token = self.issuer.issue(db, "test-client").access_token

        async def call(name, args, *, error=None):
            reply = await self.call(token, name, args)
            self.assertEqual(reply.status_code, 200, reply.text)
            result = reply.json()["result"]
            self.assertEqual(result["isError"], error is not None, reply.text)
            payload = json.loads(
                result["content"][0]["text"].removeprefix(
                    f"Error executing tool {name}: "
                )
            )
            if error:
                self.assertEqual(payload["code"], error)
            return payload

        def rpc(method, params):
            thread = params["threadId"]
            if method == "thread/read":
                if thread == "missing-thread":
                    raise RpcError({"code": -32602, "message": "Thread not found"})
                workspace = self.store.settings.workspace
                if thread == "existing-thread":
                    cwd = workspace
                elif thread == "subdir-thread":
                    cwd = workspace / "subproject"
                else:
                    cwd = workspace.with_name("foreign-workspace")
                return {"thread": {"id": thread, "cwd": str(cwd)}}
            self.assertEqual(method, "thread/turns/list")
            self.assertIn(thread, ("existing-thread", "subdir-thread"))
            return {
                "data": [
                    {
                        "id": "desktop-turn",
                        "status": "completed",
                        "items": [{"type": "agentMessage", "text": "Earlier reply"}],
                    }
                ],
            }

        async with self.mcp.session_manager.run():
            with (
                patch.object(
                    Codex, "__aenter__", return_value=Codex(self.store.settings)
                ),
                patch.object(Codex, "__aexit__", return_value=None),
                patch.object(Codex, "call", side_effect=rpc),
            ):
                created = await call(
                    "create_task", {"name": "Codex import", "request_key": "create"}
                )
                task = created["task_id"]
                bind = {"task_id": task, "binding_version": 0, "request_key": "bind"}
                for thread, error in (
                    ("foreign-thread", "workspace_mismatch"),
                    ("missing-thread", "executor_unavailable"),
                ):
                    await call(
                        "bind_codex_thread", {**bind, "thread_id": thread}, error=error
                    )
                opened = await call("get_task", {"task_id": task})
                self.assertEqual(opened["binding_version"], 0)
                with self.store.tx(False) as db:
                    self.assertIsNone(
                        db.execute(
                            "SELECT 1 FROM grants WHERE task=?", (task,)
                        ).fetchone()
                    )

                tasks = Tasks(self.store)
                tasks.grant(task, self.issuer.subject, ["memory"])
                bind["thread_id"] = "existing-thread"
                bound = await call("bind_codex_thread", bind)
                self.assertEqual(bound, {"binding_version": 1})
                self.assertEqual(await call("bind_codex_thread", bind), bound)
                with self.store.tx(False) as db:
                    self.assertEqual(
                        {
                            row["permission"]
                            for row in db.execute(
                                "SELECT permission FROM grants WHERE task=? AND actor=?",
                                (task, self.issuer.subject),
                            )
                        },
                        {"read", "history", "private_history", "memory"},
                    )
                read = {"task_id": task, **bound, "include_other_turns": True}
                history = await call("read_codex_history", read)
                self.assertEqual(history["turns"][0]["messages"], ["Earlier reply"])

                rebound = await call(
                    "bind_codex_thread",
                    {
                        "task_id": task,
                        "binding_version": 1,
                        "request_key": "bind-subdir",
                        "thread_id": "subdir-thread",
                    },
                )
                self.assertEqual(rebound, {"binding_version": 2})
                read = {"task_id": task, **rebound, "include_other_turns": True}
                sub_history = await call("read_codex_history", read)
                self.assertEqual(sub_history["turns"][0]["messages"], ["Earlier reply"])

                tasks.grant(task, self.issuer.subject, [])
                self.assertEqual(await call("bind_codex_thread", bind), bound)
                await call("read_codex_history", read, error="unavailable")

    async def test_owner_workspace_and_attachment_preview_in_local_http(self):
        tasks = Tasks(self.store)
        task = tasks.create(OWNER, "local preview", "create")["task_id"]
        tasks.grant(task, self.issuer.subject, ["read", "private_history"])
        test_image = io.BytesIO()
        Image.new("RGB", (32, 16), "red").save(test_image, "PNG")
        data = test_image.getvalue()
        (self.workspace / "picture.png").write_bytes(data)
        with self.store.tx() as db:
            attachment = Attachments(self.store).insert(
                db,
                task,
                "private.png",
                "image/png",
                data,
                [],
                private=True,
            )["attachment_id"]
        with self.issuer.transaction() as db:
            token = self.issuer.issue(db, "test-client").access_token
        async with self.mcp.session_manager.run():
            listing = await self.call(token, "workspace_list", {"task_id": task})
            self.assertFalse(listing.json()["result"]["isError"])
            self.assertIn("picture.png", listing.json()["result"]["content"][0]["text"])
            workspace_preview = await self.call(
                token,
                "view_result_file",
                {"task_id": task, "path": "picture.png", "scope": "workspace"},
            )
            reply = await self.call(
                token,
                "view_image_attachment",
                {
                    "task_id": task,
                    "attachment_id": attachment,
                },
            )
        self.assertFalse(workspace_preview.json()["result"]["isError"])
        self.assertFalse(reply.json()["result"]["isError"], reply.text)
        blocks = reply.json()["result"]["content"]
        self.assertEqual(base64.b64decode(blocks[1]["data"]), data)
        metadata = json.loads(blocks[0]["text"])
        self.assertEqual(metadata["attachment_id"], attachment)
        self.assertEqual(metadata["expires_in_seconds"], 1800)
        self.assertIn("preview_note", metadata)
        url = urlsplit(metadata["preview_url"]).path
        preview = await self.web.get(url)
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.headers["content-type"], "image/jpeg")
        with Image.open(io.BytesIO(preview.content)) as decoded:
            self.assertEqual(decoded.size, (32, 16))
        tasks.grant(task, self.issuer.subject, ["read"])
        self.assertEqual((await self.web.get(url)).status_code, 404)

    async def test_sse_key_is_read_only_scoped_and_replayable(self):
        tasks = Tasks(self.store)
        task = tasks.create(OWNER, "event test", "create")["task_id"]
        other = tasks.create(OWNER, "different task", "different")["task_id"]
        tasks.grant(task, self.issuer.subject, ["read"])
        runs = Runs(self.store)
        run = runs.dispatch(OWNER, task, 0, 0, "dispatch", "test work", 0)["run_id"]
        with self.store.tx() as db:
            db.execute("UPDATE runs SET state='dispatching' WHERE id=?", (run,))
            row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            runs.finish(
                db,
                row,
                "completed",
                {
                    "summary": "synthetic output",
                    "commands": [{"command": "private argument"}],
                    "produced_files": [{"path": "report.md"}, {"path": "secret.pem"}],
                },
            )
        events = RunEvents(self.store)
        token = events.rotate()
        headers = {"authorization": "Bearer " + token}
        with patch("bridge.web_entry.STREAM_SECONDS", 0):
            params = {"task_id": task}
            self.assertEqual(
                (await self.web.get("/events", params=params)).status_code, 401
            )
            self.assertEqual(
                (
                    await self.web.get(
                        "/events",
                        params={"task_id": other},
                        headers=headers,
                    )
                ).status_code,
                404,
            )
            reply = await self.web.get("/events", params=params, headers=headers)
            self.assertEqual(reply.status_code, 200)
            self.assertIn("text/event-stream", reply.headers["content-type"])
            self.assertIn("event: run_state", reply.text)
            self.assertNotIn("private argument", reply.text)
            payload = json.loads(
                next(
                    line[6:]
                    for line in reply.text.splitlines()
                    if line.startswith("data: ")
                )
            )
            self.assertEqual(payload["state"], "completed")
            self.assertEqual(payload["files"], ["report.md"])
            self.assertEqual(payload["summary"], "synthetic output")
            reply = await self.web.get(
                "/events",
                params=params,
                headers={**headers, "Last-Event-ID": str(payload["seq"])},
            )
            self.assertNotIn("event: run_state", reply.text)
            with self.store.tx() as db:
                db.execute("UPDATE runs SET private=1 WHERE id=?", (run,))
            reply = await self.web.get("/events", params=params, headers=headers)
            self.assertNotIn("event: run_state", reply.text)
            self.assertEqual(
                (await self.call(token, "find_tasks", {})).status_code, 401
            )
            events.rotate(revoke=True)
            self.assertEqual(
                (
                    await self.web.get(
                        "/events",
                        params=params,
                        headers=headers,
                    )
                ).status_code,
                401,
            )

    async def test_sse_pushes_a_waiting_state_after_connect(self):
        tasks, events = Tasks(self.store), RunEvents(self.store)
        task = tasks.create(OWNER, "wait for quota", "new")["task_id"]
        tasks.grant(task, self.issuer.subject, ["read"])
        run = Runs(self.store).dispatch(OWNER, task, 0, 0, "go", "synthetic", 0)[
            "run_id"
        ]
        token_hash = hashlib.sha256(events.rotate().encode()).digest()
        cursor, initial = events.batch(token_hash, task, None)
        self.assertFalse(initial)
        stream = events.stream(token_hash, task, cursor, initial)
        try:
            self.assertEqual(await anext(stream), ": connected\n\n")
            with self.store.tx() as db:
                db.execute("UPDATE runs SET state='dispatching' WHERE id=?", (run,))
                db.execute(
                    "UPDATE runs SET state='waiting_quota',error='quota' WHERE id=?",
                    (run,),
                )
                self.store.event(db, task, run, "waiting_quota", "quota")
            notice = await anext(stream)
            self.assertIn('"state":"waiting_quota"', notice)
            self.assertIn(f'"run_id":"{run}"', notice)
        finally:
            await stream.aclose()

    async def test_untrusted_redirect_and_anonymous_tool(self):
        for url in (
            "https://example.org/r/foo",
            self.callback + "?next=evil",
            self.callback + "/../../elsewhere",
        ):
            r = await self.web.post(
                "/register", json={**self.meta, "redirect_uris": [url]}
            )
            self.assertEqual(r.status_code, 400)
        r = await self.web.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "tools/call", "id": 1}
        )
        self.assertEqual(r.status_code, 401)
        self.assertIn("resource_metadata", r.headers["www-authenticate"])

    async def test_pairing_exchange_and_revocation(self):
        r = await self.web.post("/register", json=self.meta)
        self.assertEqual(r.status_code, 201)
        c = r.json()
        cred = {k: c[k] for k in ("client_id", "client_secret")}
        query = {
            "response_type": "code",
            "client_id": c["client_id"],
            "redirect_uri": self.callback,
            "scope": "bridge",
            "state": "this-flow",
            "resource": self.resource,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
        }
        refused = await self.web.get(
            "/authorize", params={**query, "resource": "https://example.org/other"}
        )
        self.assertIn("error=", refused.headers["location"])
        pair = (await self.web.get("/authorize", params=query)).headers["location"]
        page = await self.web.get(pair)
        self.assertEqual(page.headers["referrer-policy"], "same-origin")
        marker = re.search(r"<strong>([A-F0-9]+)</strong>", page.text)[1]
        self.assertEqual(
            (await self.web.post(pair, headers={"origin": self.origin})).status_code,
            200,
        )
        self.issuer.approve(marker)
        self.assertEqual(
            (
                await self.web.post(pair, headers={"origin": "https://elsewhere.org"})
            ).status_code,
            403,
        )
        callback = await self.web.post(pair, headers={"origin": self.origin})
        self.assertEqual(callback.status_code, 200)
        self.assertEqual(callback.headers["referrer-policy"], "no-referrer")
        link = html.unescape(re.search(r'<a href="([^"]+)">', callback.text)[1])
        self.assertTrue(link.startswith(self.callback + "?"))
        self.assertEqual(
            (await self.web.post(pair, headers={"origin": self.origin})).status_code,
            410,
        )
        data = parse_qs(urlsplit(link).query)
        self.assertEqual(data["state"], ["this-flow"])
        req = {
            **cred,
            "grant_type": "authorization_code",
            "code": data["code"][0],
            "redirect_uri": self.callback,
            "code_verifier": self.verifier,
        }
        for change in (
            {"code_verifier": "wrong"},
            {"resource": "https://elsewhere.org"},
            {"client_secret": "wrong"},
        ):
            self.assertGreaterEqual(
                (await self.web.post("/token", data={**req, **change})).status_code, 400
            )
        tokens = (await self.web.post("/token", data=req)).json()
        self.assertIn("access_token", tokens)
        self.assertEqual((await self.web.post("/token", data=req)).status_code, 400)
        headers = {
            "accept": "application/json, text/event-stream",
            "authorization": "Bearer " + tokens["access_token"],
        }
        rpc = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "find_tasks", "arguments": {}},
        }
        async with self.mcp.session_manager.run():
            result = await self.web.post("/mcp", json=rpc, headers=headers)
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["result"]["isError"])
        refreshed = (
            await self.web.post(
                "/token",
                data={
                    **cred,
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                },
            )
        ).json()
        self.assertEqual(refreshed["refresh_token"], tokens["refresh_token"])
        self.assertNotEqual(refreshed["access_token"], tokens["access_token"])
        await self.web.post(
            "/revoke", data={**cred, "token": refreshed["refresh_token"]}
        )
        self.assertIsNone(
            await self.issuer.load_access_token(refreshed["access_token"])
        )
