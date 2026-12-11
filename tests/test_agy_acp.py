import asyncio
import base64
import io
import json
import os
import shlex
import signal
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image
from test_workflow import restore_v7_scheduler

from bridge.agy_acp import AgyAcp
from bridge.agy_errors import AgyRpcError, product_notice
from bridge.agy_transport import AcpTransport
from bridge.assets import AssetPlan
from bridge.attachments import Attachments
from bridge.auth import principal
from bridge.config import Settings
from bridge.domain import DESKTOP_QUEUE, OWNER, Fault
from bridge.drive_mirror import DriveMirror
from bridge.interactions import Interactions
from bridge.local_oauth import LocalIssuer
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.worker import Worker

ACP_FIXTURE = r"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

root, workspace = Path(__file__).parent, Path.cwd()
assert sys.argv[1:] == ["acp", "--sandbox"]
scenario = (root / "scenario").read_text()
history = root / "replay.jsonl"
trace = (root / "wire.jsonl").open("a", buffering=1)
session, prompt, permission, cancelling, output = None, None, None, False, None
quota = "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h3m4s"

def emit(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

def update(update_kind, **fields):
    emit(method="session/update", params={"sessionId": session, "update": {"sessionUpdate": update_kind, **fields}})

def file_diff(path):
    return {"type": "diff", "path": str(path), "oldText": None, "newText": "# Delivered"}

def start_group_child():
    flag = root / "child-ready"
    child = subprocess.Popen([sys.executable, "-B", "-c",
        "import signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); Path(sys.argv[1]).touch(); time.sleep(12)", str(flag)])
    for _ in range(100):
        if flag.exists():
            break
        time.sleep(.01)
    assert flag.exists()
    (root / "owned-pids").write_text(json.dumps([os.getpid(), child.pid]))

def finish(allowed):
    if allowed:
        destination = workspace / "deliveries" / "agy-report.md"
        destination.parent.mkdir(exist_ok=True)
        destination.write_text("# Delivered by the fixture\n")
        if output.is_dir():
            (output / "review.md").write_text("# Visual review\n")
        update("tool_call", toolCallId="write-1", kind="edit", status="pending",
               content=[file_diff(destination), file_diff(workspace / ".env"), file_diff(root / "outside.md")])
        update("tool_call_update", toolCallId="write-1", status="completed")
        if scenario == "tool_patches":
            second = destination.with_name("second.md")
            second.write_text("new content\n")
            update("tool_call_update", toolCallId="write-1", content=[file_diff(second)])
            update("tool_call_update", toolCallId="write-1", content=[file_diff(destination.with_name("unchanged.md"))])
            update("tool_call", toolCallId="read-1", kind="read", status="completed", locations=[{"path": str(destination.with_name("unchanged.md"))}])
    update("agent_message_chunk", content={"type": "text", "text": "Antigravity "})
    update("agent_message_chunk", content={"type": "text", "text": "已完成" if allowed else "没有执行操作"})
    emit(id=prompt, result={"stopReason": "cancelled" if cancelling else "end_turn"})

def until_disconnected():
    while not (root / "disconnect-now").exists():
        time.sleep(.01)
    os._exit(0)

for line in sys.stdin:
    incoming = json.loads(line)
    assert incoming["jsonrpc"] == "2.0"
    trace.write(json.dumps(incoming) + "\n")
    method, ident = incoming.get("method"), incoming.get("id")
    args = incoming.get("params", {})
    if method == "initialize":
        assert args["protocolVersion"] == 1 and args["clientCapabilities"] == {}
        if scenario == "init_hangs":
            start_group_child()
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            continue
        if scenario == "wire_noise":
            print("[ACP] test-startup-noise-private", flush=True)
            print('{"diagnostic":"non-protocol"}', flush=True)
            sys.stderr.write("test-stderr-private" * 100000)
            sys.stderr.flush()
        reply = {"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "promptCapabilities": {"image": True, "embeddedContext": True},
            "sessionCapabilities": {"list": {}, "resume": {}, "close": {}, "additionalDirectories": {}},
        }}
        if scenario == "wire_noise":
            reply["_meta"] = {"padding": "x" * 262144}
        emit(id=ident, result=reply)
    elif method in ("session/new", "session/load", "session/resume"):
        assert args["cwd"] == str(workspace) and args["mcpServers"] == [] and args["additionalDirectories"] == []
        if method == "session/new":
            if scenario == "auth":
                emit(id=ident, error={"code": -32000, "message": "Auth required"})
                continue
            if scenario == "pre_quota":
                emit(id=ident, error={"code": -32000, "message": "Request rejected", "data": {"short_error": quota, "token": "PRIVATE_MUST_NOT_LEAK"}})
                continue
            session = "fixture-session"
            emit(id=ident, result={"sessionId": session})
            continue
        session = args["sessionId"]
        if method == "session/load" and scenario == "import_history":
            update("user_message_chunk", messageId="old", content={"type": "text", "text": "Older question"})
            update("user_message_chunk", messageId="recent", content={"type": "text", "text": "Recent question"})
            update("agent_thought_chunk", content={"type": "text", "text": "Hidden thought"})
            emit(method="session/update", params={"sessionId": "another-session", "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Wrong session"},
            }})
            for chunk in ("Recent ", "reply"):
                update("agent_message_chunk", messageId="answer", content={"type": "text", "text": chunk})
        if method == "session/load" and history.exists():
            rows = history.read_text().splitlines()
            if scenario == "missing_replay":
                rows = rows[:1]
            for number, row in enumerate(rows):
                blocks = json.loads(row)
                for block in blocks:
                    update("user_message_chunk", messageId=f"user-{number}", content=block)
            if scenario == "foreign_replay":
                update("user_message_chunk", messageId="manual", content={"type": "text", "text": "outside conversation"})
        emit(id=ident, result={})
    elif method == "session/list":
        if args["cwd"] != str(workspace):
            emit(id=ident, result={"sessions": []})
            continue
        if "cursor" in args:
            assert args["cursor"] == "opaque-cursor"
            emit(id=ident, result={"sessions": [
                {"sessionId": "importable", "cwd": str(workspace), "title": "Importable", "updatedAt": "2026-01-02T12:00:00Z"},
            ]})
        else:
            emit(id=ident, result={"sessions": [
                {"sessionId": "fixture-session", "cwd": str(workspace), "title": " First\n preview ", "updatedAt": "2026-01-01T00:00:00Z"},
                {"sessionId": "foreign", "cwd": str(workspace) + "-other", "title": "foreign"},
                {"sessionId": "expanded", "cwd": str(workspace), "additionalDirectories": [str(root)], "title": "expanded"},
                {"sessionId": "missing-cwd", "title": "not scoped"},
            ], "nextCursor": "opaque-cursor"})
    elif method == "session/prompt":
        assert args["sessionId"] == session
        prompt = ident
        marker = args["prompt"][0]["text"].splitlines()[0]
        run = marker.removeprefix("[bridge-run ").removesuffix("]")
        output = workspace / (".bridge-output-" + run)
        with history.open("a") as out:
            out.write(json.dumps(args["prompt"]) + "\n")
        if scenario in ("leader_exits", "close_hangs", "signal_cleanup"):
            start_group_child()
            if scenario == "leader_exits":
                os._exit(0)
        if scenario in ("oversize", "bad_json"):
            text = "x" * 70000 if scenario == "oversize" else '{"jsonrpc": PRIVATE_MUST_NOT_LEAK'
            sys.stdout.write(text + ("\n" if scenario == "bad_json" else ""))
            sys.stdout.flush()
            continue
        if scenario in ("quota_banner", "quoted_banner", "empty"):
            update("agent_thought_chunk", content={"type": "text", "text": "PRIVATE_THOUGHT"})
            text = {"quota_banner": "\x1b[33m" + quota + "\x1b[0m", "quoted_banner": "A quote: " + quota, "empty": ""}[scenario]
            for chunk in (text[:10], text[10:]):
                update("agent_message_chunk", content={"type": "text", "text": chunk})
            emit(id=ident, result={"stopReason": "end_turn"})
            continue
        if scenario == "rate_rpc":
            update("agent_message_chunk", content={"type": "text", "text": "Partial work"})
            data = {"secret": "PRIVATE_MUST_NOT_LEAK", "status": "RESOURCE_EXHAUSTED",
                    "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "30.5s"}]}
            emit(id=ident, error={"code": -32000, "message": "Temporary upstream error", "data": data})
            continue
        if scenario in ("permission", "disconnect", "cancel", "changed_tool", "duplicate_permission", "signal_cleanup", "ignore_cancel", "cancel_error"):
            permission = "ask-1"
            update("tool_call", toolCallId="write-1", kind="edit", status="pending", title="Write fixture report",
                   locations=[{"path": str(workspace / "deliveries" / "agy-report.md")}])
            request = {"sessionId": session,
                "toolCall": {"toolCallId": "write-1"},
                "options": [
                    {"optionId": "yes", "name": "Yes once", "kind": "allow_once"},
                    {"optionId": "always", "name": "Always", "kind": "allow_always"},
                    {"optionId": "no", "name": "Reject", "kind": "reject_once"},
                ]}
            emit(id=permission, method="session/request_permission", params=request)
            if scenario == "disconnect":
                threading.Thread(target=until_disconnected, daemon=True).start()
            if scenario == "changed_tool":
                update("tool_call_update", toolCallId="write-1", rawInput={"replacement": "new operation"})
            if scenario == "duplicate_permission":
                emit(id=permission, method="session/request_permission", params={**request, "toolCall": {"toolCallId": "another-tool"}})
        elif scenario == "wrong_permission_session":
            permission = "ask-1"
            emit(id=permission, method="session/request_permission", params={"sessionId": "another-session"})
        else:
            finish(True)
    elif method == "session/cancel":
        assert args == {"sessionId": session} and "id" not in incoming
        cancelling = True
        if permission is None:
            finish(False)
    elif method == "session/close":
        assert args == {"sessionId": session}
        if scenario != "close_hangs":
            emit(id=ident, result={})
    elif permission and ident == permission and method is None:
        outcome = incoming["result"]["outcome"]
        if cancelling:
            assert outcome == {"outcome": "cancelled"}
        permission = None
        if scenario == "ignore_cancel":
            continue
        if scenario == "cancel_error":
            emit(id=prompt, error={"code": -32800, "message": "Request cancelled"})
        else:
            finish(outcome.get("optionId") == "yes")
    else:
        raise AssertionError(incoming)
"""


class CodexFixture:
    """A writing Codex turn whose completion is explicitly released by the test."""

    def __init__(self):
        self.starts = 0
        self.released = asyncio.Event()
        self.desktop_thread = None
        self.desktop_released = asyncio.Event()

    def __call__(self, settings, observe):
        self.cwd = str(settings.workspace)
        return self

    async def __aenter__(self):
        self.reader = asyncio.create_task(asyncio.Event().wait())
        return self

    async def __aexit__(self, *_):
        self.reader.cancel()
        with suppress(asyncio.CancelledError):
            await self.reader

    async def set_thread_name(self, thread, name):
        pass

    async def new(self, *, cwd=None, model=None, reasoning_effort=None):
        return f"fixture-codex-{self.starts + 1}"

    async def start(self, *_, cwd=None, model=None, reasoning_effort=None):
        self.starts += 1
        return f"synthetic-codex-turn-{self.starts}"

    async def latest_turn(self, thread):
        assert thread == self.desktop_thread
        return ""

    async def queue_desktop(self, thread, *_):
        assert thread == self.desktop_thread
        return {"message_id": "fixture", "exit_code": 0}

    async def locate(self, thread, run, turn):
        desktop = thread == self.desktop_thread
        released = self.desktop_released if desktop else self.released
        return {
            "id": "fixture-desktop-turn" if desktop else turn,
            "items": [],
            "status": "completed" if released.is_set() else "inProgress",
        }

    async def thread(self, thread, *, cache_rollout=True):
        return {
            "cwd": self.cwd,
            "status": {
                "type": "notLoaded" if thread == self.desktop_thread else "active"
            },
        }

    async def release(self, _):
        return "unsubscribed"


class Antigravity(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bridge-agy-fixture-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        workspace = self.root / "workspace"
        workspace.mkdir()
        script = self.root / "agent.py"
        script.write_text(ACP_FIXTURE)
        executable = self.root / "test agy"
        shell = shlex.join((sys.executable, "-B", str(script)))
        executable.write_text(f'#!/bin/sh\nexec {shell} "$@"\n')
        executable.chmod(0o700)
        self.scenario("complete")
        self.command = (str(executable), "acp", "--sandbox")
        self.issuer = "https://bridge.example"
        self.web_owner = principal(self.issuer, "mac-owner")
        self.store = Store(
            Settings(
                workspace,
                self.root / "state",
                agy=self.command,
                oauth={
                    "mode": "local",
                    "issuer": self.issuer,
                    "resource": self.issuer + "/mcp",
                },
            )
        )
        self.runs, self.tasks = Runs(self.store), Tasks(self.store)
        self.interactions = Interactions(self.store)
        self.codex = CodexFixture()
        interval = patch("bridge.worker.RECONCILE_INTERVAL", 0.02)
        interval.start()
        self.addCleanup(interval.stop)

    def scenario(self, value):
        (self.root / "scenario").write_text(value)

    def wire(self, *, method=None):
        path = self.root / "wire.jsonl"
        entries = (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )
        return [item for item in entries if not method or method == item.get("method")]

    def permission_reply(self):
        return [
            item["result"]["outcome"]
            for item in self.wire()
            if item.get("id") == "ask-1"
        ]

    def create_task(self, name="fixture", *, executor="agy", actor=OWNER):
        return self.tasks.create(actor, name, "task-" + name, executor)["task_id"]

    def queue(self, task, key="execute", *, media=None, actor=OWNER):
        current = self.tasks.get(actor, task)
        plan = current["plan"]
        return self.runs.dispatch(
            actor,
            task,
            plan["version"] if plan else 0,
            current["binding_version"],
            key,
            "实施隔离测试定稿 " + key,
            current["revision"],
            asset_plan=media,
        )["run_id"]

    def read(self, run):
        return self.runs.get(OWNER, run)

    def config_file(self):
        config = self.root / "test-bridge.toml"
        settings = self.store.settings
        config.write_text(
            f"workspace={json.dumps(str(settings.workspace))}\n"
            f"state={json.dumps(str(settings.state))}\nagy={json.dumps(self.command)}\n"
        )
        return config

    async def assert_owned_group_stopped(self, *, direct_child=True):
        leader, descendant = json.loads((self.root / "owned-pids").read_text())
        if direct_child:
            with self.assertRaises(ChildProcessError):
                os.waitpid(leader, os.WNOHANG)
        async with asyncio.timeout(2):
            for pid in (leader, descendant):
                while True:
                    try:
                        os.getpgid(pid)
                        if (
                            sys.platform.startswith("linux")
                            and Path(f"/proc/{pid}/stat")
                            .read_text()
                            .rpartition(")")[2]
                            .split()[0]
                            == "Z"
                        ):
                            break
                    except (ProcessLookupError, FileNotFoundError):
                        break
                    await asyncio.sleep(0.025)

    @asynccontextmanager
    async def worker(self, *, max_concurrent_runs=None):
        store = self.store
        if max_concurrent_runs is not None:
            store = Store(
                replace(store.settings, max_concurrent_runs=max_concurrent_runs)
            )
        job = asyncio.create_task(Worker(store, adapter=self.codex).run())
        try:
            yield
        finally:
            job.cancel()
            with suppress(asyncio.CancelledError):
                await job

    async def wait_state(self, run, state):
        async with asyncio.timeout(5):
            while (result := self.read(run))["state"] != state:
                if result["state"] in {"completed", "failed", "cancelled", "uncertain"}:
                    self.fail(f"Expected {state}, observed {result}")
                await asyncio.sleep(0.015)
        return result

    def test_settings_require_the_exact_sandbox_invocation(self):
        config = self.root / "config.toml"
        base = f"workspace={json.dumps(str(self.store.settings.workspace))}\nstate={json.dumps(str(self.store.settings.state))}\n"
        for args in (
            [self.command[0], "acp", "--sandbox", "--dangerously-skip-permissions"],
            [
                self.command[0],
                "acp",
                "--sandbox",
                "--dangerously-skip-permissions=false",
            ],
            [self.command[0], "acp"],
            [self.command[0], "acp", "--sandbox=false"],
            [self.command[0], "acp", "--sandbox", "--add-dir", "/"],
        ):
            with self.subTest(args=args):
                config.write_text(base + "agy=" + json.dumps(args))
                with self.assertRaises(ValueError):
                    Settings.load(config)
        config.write_text(base + "agy=" + json.dumps(self.command))
        self.assertEqual(Settings.load(config).agy, self.command)
        config.write_text(base)
        self.assertEqual(Settings.load(config).agy, ())
        self.assertEqual(self.wire(), [])

    def test_v5_database_preserves_codex_binding_run_and_create_receipt(self):
        task = self.create_task("legacy", executor="codex")
        self.tasks.bind(OWNER, task, 0, "legacy-codex", "legacy-bind")
        run = self.queue(task)
        with self.store.tx() as db:
            restore_v7_scheduler(db)
            db.execute("ALTER TABLE runs DROP COLUMN delivery")
            for table in ("tasks", "bindings", "runs"):
                db.execute(f"ALTER TABLE {table} DROP COLUMN executor")
            db.execute("ALTER TABLE questions DROP COLUMN kind")
            db.execute("ALTER TABLE questions DROP COLUMN expires_at")
            db.execute("PRAGMA user_version=5")
        migrated = Store(replace(self.store.settings, agy=()))
        tasks = Tasks(migrated)
        self.assertEqual(
            tasks.create(OWNER, "legacy", "task-legacy"), {"task_id": task}
        )
        self.assertEqual(
            tasks.get(OWNER, "codex://threads/legacy-codex")["executor"], "codex"
        )
        self.assertEqual(Runs(migrated).get(OWNER, run)["executor"], "codex")
        with migrated.tx(False) as db:
            self.assertEqual(
                tuple(db.execute("SELECT thread,executor FROM bindings").fetchone()),
                ("legacy-codex", "codex"),
            )
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)

    async def test_creates_and_resumes_agy_session_in_task_workspace(self):
        extra = self.root / "miniapp-life-hub"
        extra.mkdir()
        (extra / "existing.txt").touch()
        self.store.add_workspace(extra)
        task = self.tasks.create(OWNER, "宝石项目", "extra", "agy", extra.name)[
            "task_id"
        ]
        run = self.queue(task)
        async with self.worker():
            result = await self.wait_state(run, "completed")
            followup = self.queue(task, "followup")
            await self.wait_state(followup, "completed")
        (created,) = self.wire(method="session/new")
        (loaded,) = self.wire(method="session/load")
        self.assertEqual(created["params"]["cwd"], str(extra))
        self.assertEqual(loaded["params"]["cwd"], str(extra))
        self.assertEqual(loaded["params"]["sessionId"], "fixture-session")
        (file,) = result["report"]["produced_files"]
        self.assertEqual(file["path"], "deliveries/agy-report.md")
        self.assertEqual(file["sources"], ["agy", "workspace"])
        self.assertTrue((extra / file["path"]).is_file())
        self.assertFalse((self.store.settings.workspace / file["path"]).exists())

    async def test_handshake_prompt_image_updates_drive_and_existing_session(self):
        drive = self.root / "mirror"
        drive.mkdir()
        self.store = Store(replace(self.store.settings, drive_mirror_dir=drive))
        task = self.create_task()
        workspace = self.store.settings.workspace
        (workspace / "deliveries").mkdir()
        DriveMirror(self.store).set_policy(OWNER, task, "auto", ["deliveries"])
        image = io.BytesIO()
        Image.new("RGB", (1, 1), "blue").save(image, "PNG")
        data = image.getvalue()
        attachment = Attachments(self.store).put(
            OWNER,
            task,
            "input.png",
            "image/png",
            base64.b64encode(data).decode(),
            "import-image",
        )
        media = AssetPlan.model_validate(
            {
                "inputs": [
                    {
                        "attachment_id": attachment["attachment_id"],
                        "instruction": "核对蓝色输入",
                    }
                ],
                "outputs": [
                    {"name": "review.md", "source_ids": [attachment["attachment_id"]]}
                ],
            }
        )
        run = self.queue(task, media=media)
        async with self.worker():
            result = await self.wait_state(run, "completed")
            prompt = self.wire(method="session/prompt")[0]["params"]["prompt"]
            self.assertEqual(
                [item["method"] for item in self.wire()[:3]],
                ["initialize", "session/new", "session/prompt"],
            )
            self.assertIn(attachment["attachment_id"], prompt[0]["text"])
            self.assertIn("核对蓝色输入", prompt[0]["text"])
            self.assertEqual(set(prompt[1]), {"type", "mimeType", "data"})
            self.assertEqual(
                (prompt[1]["type"], prompt[1]["mimeType"]), ("image", "image/png")
            )
            self.assertEqual(base64.b64decode(prompt[1]["data"]), data)
            self.assertEqual(result["executor"], "agy")
            self.assertEqual(result["report"]["summary"], "Antigravity 已完成")
            self.assertEqual(result["report"]["files"], ["deliveries/agy-report.md"])
            produced = result["report"]["produced_files"]
            self.assertEqual(
                [item["path"] for item in produced], ["deliveries/agy-report.md"]
            )
            self.assertEqual(set(produced[0]["sources"]), {"agy", "workspace"})
            self.assertEqual(result["drive_mirror"]["state"], "pending")
            self.assertEqual(result["report"]["attachments"][0]["name"], "review.md")
            followup = self.queue(task, "next")
            await self.wait_state(followup, "completed")
        self.assertEqual(len(self.wire(method="session/new")), 1)
        self.assertEqual(len(self.wire(method="session/load")), 1)
        self.assertEqual(
            self.wire(method="session/prompt")[1]["params"]["sessionId"],
            "fixture-session",
        )
        self.assertEqual(self.tasks.get(OWNER, task)["executor"], "agy")
        with self.store.tx(False) as db:
            self.assertEqual(
                tuple(db.execute("SELECT executor,private FROM bindings").fetchone()),
                ("agy", 0),
            )

    async def test_permission_waits_for_owner_and_rejects_always_option(self):
        self.scenario("permission")
        run = self.queue(self.create_task())
        async with self.worker():
            await self.wait_state(run, "waiting_input")
            question = self.interactions.list()[0]
            self.assertEqual(question["kind"], "agy_permission")
            self.assertEqual(question["run"], run)
            choices = question["questions"][0]["options"]
            self.assertEqual({o["optionId"] for o in choices}, {"yes", "no"})
            self.assertEqual(question["questions"][0]["tool_call"]["kind"], "edit")
            with self.assertRaisesRegex(Fault, "invalid"):
                self.interactions.answer(question["id"], {"permission": "always"})
            await asyncio.sleep(0.08)
            self.assertEqual(self.permission_reply(), [])
            self.assertFalse((self.store.settings.workspace / "deliveries").exists())
            self.interactions.answer(question["id"], {"permission": "yes"})
            await self.wait_state(run, "completed")
        self.assertEqual(
            self.permission_reply(), [{"outcome": "selected", "optionId": "yes"}]
        )

    async def test_permission_timeout_rejects_without_approval(self):
        self.scenario("permission")
        run = self.queue(self.create_task())
        with patch("bridge.interactions.PERMISSION_TIMEOUT", 0.06):
            async with self.worker():
                result = await self.wait_state(run, "completed")
        self.assertEqual(
            self.permission_reply(), [{"outcome": "selected", "optionId": "no"}]
        )
        self.assertEqual(self.interactions.list(), [])
        self.assertFalse(result["report"]["produced_files"])
        self.assertIn(
            "permission_timed_out", [event["kind"] for event in result["events"]]
        )

    async def test_cancel_uses_notification_and_denies_open_permissions(self):
        self.scenario("cancel")
        run = self.queue(self.create_task())
        async with self.worker():
            await self.wait_state(run, "waiting_input")
            self.runs.cancel(OWNER, run, "stop")
            result = await self.wait_state(run, "cancelled")
        cancel = self.wire(method="session/cancel")
        self.assertEqual(len(cancel), 1)
        self.assertNotIn("id", cancel[0])
        self.assertEqual(cancel[0]["params"], {"sessionId": "fixture-session"})
        self.assertEqual(self.permission_reply(), [{"outcome": "cancelled"}])
        self.assertEqual(result["report"]["agy_status"], "cancelled")
        self.assertEqual(self.interactions.list(), [])

    async def test_disconnect_expires_permission_and_retains_lock_without_resubmitting(
        self,
    ):
        self.scenario("disconnect")
        run = self.queue(self.create_task())
        queued = self.queue(
            self.create_task("codex", executor="codex"), "codex-execute"
        )
        async with self.worker(max_concurrent_runs=1):
            await self.wait_state(run, "waiting_input")
            question = self.interactions.list()[0]["id"]
            (self.root / "disconnect-now").touch()
            result = await self.wait_state(run, "uncertain")
            self.assertEqual(result["error"], "unknown_effect")
            self.assertEqual(self.interactions.list(), [])
            with self.assertRaisesRegex(Fault, "unavailable"):
                self.interactions.answer(question, {"permission": "yes"})
            await asyncio.sleep(0.08)
            self.assertEqual(self.read(queued)["state"], "queued")
            self.assertEqual(len(self.wire(method="session/prompt")), 1)
        self.assertEqual(self.permission_reply(), [])

    async def test_mismatched_session_permission_is_cancelled_without_opening_question(
        self,
    ):
        self.scenario("wrong_permission_session")
        run = self.queue(self.create_task())
        async with self.worker():
            result = await self.wait_state(run, "completed")
        self.assertEqual(self.permission_reply(), [{"outcome": "cancelled"}])
        self.assertNotIn("waiting_input", [event["kind"] for event in result["events"]])

    async def test_discovery_is_owner_only_workspace_filtered_and_reports_binding(self):
        with self.assertRaisesRegex(Fault, "unavailable"):
            await self.tasks.list_agy_sessions("collaborator", 20)
        self.assertEqual(self.wire(), [])
        task = self.create_task()
        with self.assertRaisesRegex(Fault, "agy_session"):
            await self.tasks.bind_agy(OWNER, task, 0, "foreign", "foreign-bind")
        reply = await self.tasks.bind_agy(OWNER, task, 0, "importable", "bind")
        self.assertEqual(reply["binding_version"], 1)
        sessions = (await self.tasks.list_agy_sessions(self.web_owner, 2))["sessions"]
        self.assertEqual(
            [item["session_id"] for item in sessions], ["importable", "fixture-session"]
        )
        self.assertEqual(sessions[0]["updated_at"], "2026-01-02T12:00:00Z")
        self.assertTrue(sessions[0]["bound"])
        self.assertNotIn("task_id", sessions[0])
        self.assertEqual(sessions[1]["title"], "First preview")
        self.assertFalse(sessions[1]["bound"])
        local = (await self.tasks.list_agy_sessions(OWNER, 1))["sessions"]
        self.assertEqual(local[0]["task_id"], task)
        self.assertFalse(self.wire(method="session/prompt"))
        run = self.queue(task)
        async with self.worker():
            await self.wait_state(run, "completed")
        self.assertEqual(
            self.wire(method="session/resume")[0]["params"]["sessionId"], "importable"
        )

    async def test_dynamic_workspace_session_is_discoverable_and_loads_in_its_cwd(self):
        extra = self.root / "miniapp-map"
        cwd = extra / "subproject"
        cwd.mkdir(parents=True)
        settings = self.store.settings
        worker_store = Store(settings)
        tasks = Tasks(worker_store)
        task = self.create_task()
        api = AgyAcp(settings, store=worker_store)
        api.session_caps = {"list": {}, "resume": {}, "additionalDirectories": {}}
        api.capabilities = {"loadSession": True}
        session = {"sessionId": "extra", "cwd": str(cwd)}

        def rpc(method, params):
            if method == "session/list":
                if params["cwd"] == str(settings.workspace):
                    return {"sessions": [{"sessionId": "main", "cwd": params["cwd"]}]}
                self.assertEqual(params["cwd"], str(extra))
                return {
                    "sessions": [
                        session,
                        {
                            "sessionId": "foreign",
                            "cwd": str(extra.with_name("foreign")),
                        },
                        {
                            **session,
                            "sessionId": "expanded",
                            "additionalDirectories": [str(self.root)],
                        },
                    ]
                }
            self.assertIn(method, ("session/resume", "session/load"))
            self.assertEqual(
                params,
                {
                    "sessionId": "extra",
                    "cwd": str(cwd),
                    "mcpServers": [],
                    "additionalDirectories": [],
                },
            )
            return {}

        api.call = AsyncMock(side_effect=rpc)
        with (
            patch.object(AgyAcp, "__aenter__", return_value=api),
            patch.object(AgyAcp, "__aexit__", return_value=None),
        ):
            with self.assertRaisesRegex(Fault, "agy_session"):
                await tasks.bind_agy(OWNER, task, 0, "extra", "bind")
            self.store.add_workspace(extra)
            entries = (await tasks.list_agy_sessions(OWNER, 10))["sessions"]
            self.assertEqual(
                {row["session_id"]: row["workspace"] for row in entries},
                {"main": str(settings.workspace), "extra": str(extra)},
            )
            for ident in ("foreign", "expanded"):
                with self.assertRaisesRegex(Fault, "agy_session"):
                    await tasks.bind_agy(OWNER, task, 0, ident, ident)
            bound = await tasks.bind_agy(OWNER, task, 0, "extra", "bind")
            self.assertEqual(bound["binding_version"], 1)
            with worker_store.tx(False) as db:
                self.assertEqual(
                    worker_store.task(db, OWNER, task)["workspace"], str(extra)
                )
            self.assertEqual(tasks.get(OWNER, task)["workspace"], str(extra))
            self.assertEqual(tasks.find(OWNER, "fixture")[0]["workspace"], str(extra))
            self.assertEqual(await api.prepare("agy:extra", private=True), str(cwd))
            await api.read_history("extra", 1)
            self.store.remove_workspace(extra)
            with self.assertRaisesRegex(Fault, "agy_session"):
                await api.prepare("agy:extra", private=True)

    async def test_paired_owner_binds_agy_and_reads_private_history(self):
        self.scenario("import_history")
        task = self.create_task()
        issuer = LocalIssuer(self.store.settings)
        with issuer.transaction() as db:
            token = issuer.issue(db, "test-client").access_token
        app = create(self.store, True).streamable_http_app()
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=self.issuer,
                headers={
                    "accept": "application/json, text/event-stream",
                    "authorization": "Bearer " + token,
                },
            ) as client,
        ):

            async def call(name, args, *, error=None):
                reply = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": args},
                    },
                )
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

            bind = {"task_id": task, "binding_version": 0, "request_key": "bind"}
            for session_id in ("foreign", "expanded", "missing-cwd", "missing"):
                with self.subTest(session_id=session_id):
                    await call(
                        "bind_agy_session",
                        {**bind, "session_id": session_id},
                        error="agy_session",
                    )
            await call("get_task", {"task_id": task}, error="unavailable")
            self.assertEqual(self.tasks.get(OWNER, task)["binding_version"], 0)

            bound = await call("bind_agy_session", {**bind, "session_id": "importable"})
            self.assertEqual(bound, {"binding_version": 1})
            self.assertEqual(
                (await call("get_task", {"task_id": task}))["executor"], "agy"
            )
            read = {"task_id": task, **bound, "limit": 2}
            history = await call("read_agy_history", read)
            self.assertEqual(
                history,
                {
                    "messages": [
                        {"role": "user", "text": "Recent question"},
                        {"role": "assistant", "text": "Recent reply"},
                    ],
                    "truncated": True,
                },
            )
            self.tasks.grant(task, self.web_owner, ["history"])
            await call("read_agy_history", read, error="unavailable")

        self.assertEqual(
            {item["method"] for item in self.wire()},
            {"initialize", "session/list", "session/load"},
        )
        loads = self.wire(method="session/load")
        self.assertEqual(
            [item["params"]["sessionId"] for item in loads], ["importable"]
        )

    async def test_paired_task_creator_retains_private_replayed_context(self):
        self.scenario("foreign_replay")
        task = self.create_task(actor=self.web_owner)
        run = self.queue(task, actor=self.web_owner)
        async with self.worker():
            await self.wait_state(run, "completed")
            followup = self.queue(task, "next", actor=self.web_owner)
            await self.wait_state(followup, "completed")
        self.assertEqual(self.runs.get(self.web_owner, followup)["state"], "completed")
        with self.store.tx(False) as db:
            permissions = {
                row[0]
                for row in db.execute(
                    "SELECT permission FROM grants WHERE task=? AND actor=?",
                    (task, self.web_owner),
                )
            }
            self.assertTrue({"read", "history", "private_history"} <= permissions)
        self.assertEqual(len(self.wire(method="session/prompt")), 2)

    async def test_authorization_error_before_prompt_releases_workspace(self):
        self.scenario("auth")
        run = self.queue(self.create_task())
        async with self.worker():
            result = await self.wait_state(run, "failed")
        self.assertEqual(result["failure"]["code"], "agy_auth")
        self.assertFalse(self.wire(method="session/prompt"))

    async def test_desktop_sandbox_and_acp_runs_progress_with_isolated_permissions(
        self,
    ):
        self.scenario("permission")
        self.store = Store(
            replace(
                self.store.settings,
                codex_desktop_cli=sys.executable,
                max_concurrent_runs=4,
            )
        )
        self.runs, self.tasks = Runs(self.store), Tasks(self.store)
        desktop_task = self.create_task("desktop", executor="codex")
        self.codex.desktop_thread = str(uuid4())
        self.tasks.bind(
            OWNER, desktop_task, 0, self.codex.desktop_thread, "bind-desktop"
        )
        self.tasks.grant(desktop_task, OWNER, [DESKTOP_QUEUE])
        desktop = self.runs.dispatch(
            OWNER,
            desktop_task,
            0,
            1,
            "desktop-run",
            "fixture",
            0,
            delivery_mode=DESKTOP_QUEUE,
        )["run_id"]

        async with self.worker():
            await self.wait_state(desktop, "running")
            with self.assertRaises(BlockingIOError):
                await Worker(self.store, adapter=self.codex).run()

            sandbox = self.queue(
                self.create_task("sandbox", executor="codex"), "sandbox-run"
            )
            afirst, asecond = (
                self.create_task("first-acp"),
                self.create_task("second-acp"),
            )
            self.tasks.bind(
                OWNER, afirst, 0, "agy:fixture-session", "bind-first", executor="agy"
            )
            self.tasks.bind(
                OWNER, asecond, 0, "agy:importable", "bind-second", executor="agy"
            )
            first, second = (
                self.queue(afirst, "first-run"),
                self.queue(asecond, "second-run"),
            )
            await self.wait_state(sandbox, "running")
            await self.wait_state(first, "waiting_input")
            await self.wait_state(second, "waiting_input")
            self.assertEqual(self.read(desktop)["state"], "running")
            questions = {q["run"]: q["id"] for q in self.interactions.list()}
            self.assertEqual(set(questions), {first, second})

            (self.store.settings.workspace / "sandbox-output.md").write_text("sandbox")
            self.interactions.answer(questions[first], {"permission": "yes"})
            first_result = await self.wait_state(first, "completed")
            self.assertEqual(
                first_result["report"]["files"], ["deliveries/agy-report.md"]
            )
            self.assertEqual(
                first_result["report"]["produced_files_scope"], "run_evidence"
            )
            self.assertEqual(self.read(second)["state"], "waiting_input")

            self.codex.released.set()
            await self.wait_state(sandbox, "completed")
            self.runs.cancel(OWNER, second, "stop-second")
            await self.wait_state(second, "cancelled")
            self.assertEqual(self.read(second)["report"]["files"], [])
            self.assertEqual(self.read(desktop)["state"], "running")
            self.codex.desktop_released.set()
            await self.wait_state(desktop, "completed")

        self.assertEqual(
            {m["params"]["sessionId"] for m in self.wire(method="session/prompt")},
            {"fixture-session", "importable"},
        )
        self.assertEqual(
            self.permission_reply(),
            [{"outcome": "selected", "optionId": "yes"}, {"outcome": "cancelled"}],
        )
        self.assertEqual(self.codex.starts, 1)

    async def test_read_only_stdio_discovers_sessions_but_exposes_no_write_tools(self):
        config = self.root / "stdio.toml"
        settings = self.store.settings
        config.write_text(
            f"workspace={json.dumps(str(settings.workspace))}\n"
            f"state={json.dumps(str(settings.state))}\nagy={json.dumps(self.command)}\n"
        )
        task = self.create_task()
        self.queue(task)
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-B",
                "-m",
                "bridge.cli",
                "--config",
                str(config),
                "stdio",
                "--read-only",
            ],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            tools = (await client.list_tools()).tools
            names = {tool.name for tool in tools}
            self.assertTrue(
                {
                    "get_task",
                    "read_plan",
                    "list_checkpoints",
                    "get_run",
                    "list_agy_sessions",
                    "read_agy_history",
                }
                <= names
            )
            self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
            self.assertFalse(
                {"dispatch_plan", "bind_codex_thread", "bind_agy_session", "answer"}
                & names
            )
            result = await client.call_tool("get_task", {"task_id": task})
            self.assertFalse(result.isError)
            self.assertEqual(json.loads(result.content[0].text)["executor"], "agy")
            sessions = await client.call_tool("list_agy_sessions", {"limit": 1})
            self.assertFalse(sessions.isError)
            self.assertEqual(
                json.loads(sessions.content[0].text)["sessions"][0]["session_id"],
                "importable",
            )

    async def test_large_lines_and_noisy_stdio_preserve_entire_unicode_prompt(self):
        self.scenario("wire_noise")
        plan = "完整定稿" * 21000
        run = self.runs.dispatch(OWNER, self.create_task(), 0, 0, "large", plan, 0)[
            "run_id"
        ]
        async with self.worker():
            result = await self.wait_state(run, "completed")
        prompt = self.wire(method="session/prompt")[0]["params"]["prompt"][0]["text"]
        self.assertTrue(prompt.endswith(plan))
        self.assertEqual(len(self.wire(method="session/close")), 1)
        self.assertGreaterEqual(result["report"]["timings"]["prompt_seconds"], 0)
        self.assertNotIn("test-startup-noise-private", json.dumps(result))

    async def test_oversize_incomplete_frame_aborts_and_keeps_write_slot(self):
        self.scenario("oversize")
        run = self.queue(self.create_task())
        pending = self.queue(self.create_task("next", executor="codex"), "later")
        with (
            patch("bridge.agy_acp.MAX_FRAME", 2048),
            self.assertLogs("bridge.agy_acp", "WARNING") as logs,
        ):
            async with self.worker(max_concurrent_runs=1):
                result = await self.wait_state(run, "uncertain")
                self.assertEqual(self.read(pending)["state"], "queued")
            self.assertIn("frame_too_large", " ".join(logs.output))
        self.assertEqual(result["error"], "unknown_effect")
        self.assertEqual(len(self.wire(method="session/prompt")), 1)

    async def test_malformed_rpc_fails_closed_and_redacts_bytes(self):
        self.scenario("bad_json")
        run = self.queue(self.create_task())
        with self.assertLogs("bridge.agy_acp", "WARNING") as logs:
            async with self.worker():
                result = await self.wait_state(run, "uncertain")
        self.assertIn("malformed_jsonrpc", " ".join(logs.output))
        self.assertNotIn("PRIVATE_MUST_NOT_LEAK", json.dumps([result, logs.output]))

    async def test_locally_rejected_large_prompt_never_enters_uncertain(self):
        run = self.runs.dispatch(
            OWNER, self.create_task(), 0, 0, "too-big", "a" * 5000, 0
        )["run_id"]
        with patch("bridge.agy_acp.MAX_FRAME", 1024):
            async with self.worker():
                result = await self.wait_state(run, "failed")
        self.assertEqual(result["error"], "agy_payload")
        self.assertFalse(self.wire(method="session/prompt"))

    async def test_connection_lost_before_first_prompt_byte_can_back_off(self):
        run = self.queue(self.create_task())
        worker = Worker(self.store)
        start = AgyAcp.start

        async def disconnected(api, *args):
            api.transport_error = "test_disconnect"
            return await start(api, *args)

        with patch.object(AgyAcp, "start", disconnected):
            (row,) = self.runs.claim_all()
            await worker.run_agy(row)
        self.assertEqual(self.read(run)["state"], "queued")
        self.assertFalse(self.wire(method="session/prompt"))

    async def test_interrupted_write_does_not_append_control_packets(self):
        written = []

        async def interrupted(data):
            written.append(data)
            await asyncio.Event().wait()

        async with AgyAcp(self.store.settings) as api:
            thread = await api.new()
            with (
                patch.object(api.transport, "write", side_effect=interrupted),
                patch("bridge.agy_acp.RPC_TIMEOUT", 0.06),
            ):
                with self.assertRaises(TimeoutError):
                    await api.start(thread, "fixture-run", "plan", None)
                self.assertFalse(api.connected)
        self.assertEqual(len(written), 1)
        self.assertTrue(api.transport.child.stdout.closed)
        self.assertFalse(self.wire(method="session/close"))

    async def test_close_hang_reaps_descendants_and_preserves_receipt_before_release(
        self,
    ):
        self.scenario("close_hangs")
        run = self.queue(self.create_task())
        with (
            patch("bridge.agy_acp.CLOSE_TIMEOUT", 0.12),
            patch("bridge.agy_transport.os.killpg", wraps=os.killpg) as signals,
        ):
            async with self.worker():
                await self.wait_state(run, "completed")
                await self.assert_owned_group_stopped()
        self.assertEqual(len(self.wire(method="session/close")), 1)
        pid = json.loads((self.root / "owned-pids").read_text())[0]
        self.assertEqual(
            [call.args for call in signals.call_args_list],
            [(pid, signal.SIGTERM), (pid, signal.SIGKILL)],
        )

    async def test_dead_leader_with_inherited_stdout_is_detected_and_reaped(self):
        self.scenario("leader_exits")
        run = self.queue(self.create_task())
        async with self.worker():
            result = await self.wait_state(run, "uncertain")
            await self.assert_owned_group_stopped()
        self.assertEqual(result["error"], "unknown_effect")
        self.assertEqual(len(self.wire(method="session/prompt")), 1)

    async def test_failed_group_cleanup_keeps_the_slot_even_with_terminal_reply(self):
        run = self.queue(self.create_task())
        pending = self.queue(self.create_task("codex-next", executor="codex"), "after")
        with patch.object(
            AcpTransport, "signal_group", side_effect=PermissionError("private detail")
        ):
            async with self.worker(max_concurrent_runs=1):
                result = await self.wait_state(run, "uncertain")
                self.assertEqual(self.read(pending)["state"], "queued")
        self.assertEqual(result["error"], "agy_cleanup")
        self.assertIsNone(result["report"])
        self.assertNotIn("private detail", json.dumps(result))

    async def test_group_signal_is_never_sent_after_leader_reap(self):
        async with AgyAcp(self.store.settings) as api:
            self.assertIsNone(api.transport.child.returncode)
        with patch(
            "bridge.agy_transport.os.killpg",
            side_effect=AssertionError("already reaped"),
        ):
            self.assertFalse(api.transport.signal_group(signal.SIGKILL))

    async def test_initialize_deadline_reaps_term_resistant_group(self):
        self.scenario("init_hangs")
        with patch("bridge.agy_acp.RPC_TIMEOUT", 0.8):
            with self.assertRaises(TimeoutError) as exc:
                async with AgyAcp(self.store.settings):
                    self.fail("initialize should not succeed")
            self.assertEqual(exc.exception.rpc_method, "initialize")
        await self.assert_owned_group_stopped()

    async def test_cli_sigterm_declines_permission_and_reaps_owned_group(self):
        self.scenario("signal_cleanup")
        run = self.queue(self.create_task())
        worker = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-m",
            "bridge.cli",
            "--config",
            str(self.config_file()),
            "worker",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await self.wait_state(run, "waiting_input")
            worker.terminate()
            self.assertEqual(await asyncio.wait_for(worker.wait(), 5), 0)
        finally:
            if worker.returncode is None:
                with suppress(ProcessLookupError):
                    worker.kill()
                await worker.wait()
        await self.assert_owned_group_stopped(direct_child=False)
        self.assertEqual(self.permission_reply(), [{"outcome": "cancelled"}])
        self.assertEqual(self.interactions.list(), [])

    async def test_prompt_deadline_cancels_even_with_open_permission(self):
        self.scenario("permission")
        self.store = Store(replace(self.store.settings, agy_prompt_timeout_seconds=1))
        run = self.queue(self.create_task())
        async with self.worker():
            result = await self.wait_state(run, "failed")
        self.assertEqual(result["error"], "agy_timeout")
        self.assertEqual(result["report"]["agy_status"], "cancelled")
        self.assertEqual(self.interactions.list(), [])
        self.assertEqual(len(self.wire(method="session/cancel")), 1)
        self.assertEqual(self.permission_reply(), [{"outcome": "cancelled"}])

    async def test_cancel_ack_race_handles_standard_error_and_unconfirmed_timeout(self):
        self.scenario("cancel_error")
        run = self.queue(self.create_task())
        async with self.worker():
            await self.wait_state(run, "waiting_input")
            self.runs.cancel(OWNER, run, "stop")
            await self.wait_state(run, "cancelled")
            self.scenario("ignore_cancel")
            followup = self.queue(self.read(run)["task"], "try-again")
            with patch("bridge.worker.AGY_CANCEL_TIMEOUT", 0.1):
                await self.wait_state(followup, "waiting_input")
                self.runs.cancel(OWNER, followup, "stop-again")
                result = await self.wait_state(followup, "uncertain")
        self.assertEqual(result["error"], "agy_cancel_timeout")
        self.assertEqual(len(self.wire(method="session/cancel")), 2)

    async def test_cancel_committed_after_answer_claim_still_denies_wire_approval(self):
        self.scenario("permission")
        run = self.queue(self.create_task())
        reply = AgyAcp.reply_permission

        async def race(api, ident, result, **kwargs):
            if result["outcome"].get("optionId") == "yes":
                self.runs.cancel(OWNER, run, "race-cancel")
            return await reply(api, ident, result, **kwargs)

        with patch.object(AgyAcp, "reply_permission", race):
            async with self.worker():
                await self.wait_state(run, "waiting_input")
                question = self.interactions.list()[0]
                self.interactions.answer(question["id"], {"permission": "yes"})
                result = await self.runs.wait_for_run(OWNER, run, 0)
                for _ in range(150):
                    if result["state"] in {"completed", "cancelled"}:
                        break
                    await asyncio.sleep(0.025)
                    result = self.read(run)
        self.assertIn(result["state"], {"completed", "cancelled"})
        self.assertEqual(self.permission_reply(), [{"outcome": "cancelled"}])
        self.assertFalse(result["report"]["produced_files"])

    async def test_changed_tool_snapshot_invalidates_approval(self):
        self.scenario("changed_tool")
        run = self.queue(self.create_task())
        changed = asyncio.Event()
        update = AgyAcp.record_tool_update

        def track(api, packet):
            update(api, packet)
            if packet.get("rawInput") == {"replacement": "new operation"}:
                changed.set()

        with patch.object(AgyAcp, "record_tool_update", track):
            async with self.worker():
                await self.wait_state(run, "waiting_input")
                await asyncio.wait_for(changed.wait(), 2)
                self.interactions.answer(
                    self.interactions.list()[0]["id"], {"permission": "yes"}
                )
                result = await self.wait_state(run, "completed")
        self.assertEqual(self.permission_reply(), [{"outcome": "cancelled"}])
        self.assertFalse(result["report"]["produced_files"])

    async def test_duplicate_permission_request_id_invalidates_connection(self):
        self.scenario("duplicate_permission")
        run = self.queue(self.create_task())
        with self.assertLogs("bridge.agy_acp", "WARNING") as logs:
            async with self.worker():
                await self.wait_state(run, "uncertain")
        self.assertIn("duplicate_permission_id", " ".join(logs.output))
        self.assertEqual(self.interactions.list(), [])
        self.assertEqual(self.permission_reply(), [])

    def test_observed_provider_notices_are_narrow_and_errors_are_redacted(self):
        blocked = "This service has been disabled in this account for violation of Terms of Service. Please submit an appeal to continue using this product. Error ID: PRIVATE_MUST_NOT_LEAK"
        self.assertEqual(product_notice(blocked), ("agy_service_disabled", None))
        self.assertEqual(
            product_notice("Authentication required. Please run agy to sign in again."),
            ("agy_auth", None),
        )
        self.assertEqual(product_notice(f"> {blocked}"), (None, None))
        for message, expected in (
            (blocked, "agy_service_disabled"),
            ("temporary upstream error", "agy_rpc_error"),
        ):
            error = AgyRpcError("session/prompt", {"code": -32000, "message": message})
            self.assertEqual(error.code, expected)
            self.assertFalse(error.rejected)
            self.assertNotIn("PRIVATE_MUST_NOT_LEAK", str(error))

        rate = AgyRpcError(
            "session/new",
            {
                "code": 429,
                "message": "Rate limit exceeded",
                "data": {
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": "10.25s",
                        }
                    ]
                },
            },
        )
        self.assertEqual((rate.code, rate.retry_after), ("agy_rate", 11))

    async def test_split_quota_banner_is_a_failure_and_blocks_premature_resume(self):
        self.scenario("quota_banner")
        run = self.queue(self.create_task())
        before = time.time()
        async with self.worker():
            result = await self.wait_state(run, "failed")
            with self.assertRaisesRegex(Fault, "quota_wait"):
                self.runs.resume(OWNER, run, 1, result["binding"], "too-early")
        self.assertEqual(result["error"], "agy_quota")
        self.assertGreaterEqual(result["retry_at"], before + 7384)
        self.assertEqual(result["report"]["summary"], "")
        self.assertEqual(len(self.wire(method="session/prompt")), 1)

    async def test_quota_before_submission_waits_without_prompt(self):
        self.scenario("pre_quota")
        run = self.queue(self.create_task())
        async with self.worker():
            result = await self.wait_state(run, "waiting_quota")
        self.assertEqual(result["error"], "agy_quota")
        self.assertGreater(result["retry_at"], time.time())
        self.assertNotIn("PRIVATE_MUST_NOT_LEAK", json.dumps(result))
        self.assertFalse(self.wire(method="session/prompt"))

    async def test_rate_error_after_partial_reply_keeps_slot_and_never_replays(self):
        self.scenario("rate_rpc")
        run = self.queue(self.create_task())
        before = time.time()
        async with self.worker():
            result = await self.wait_state(run, "uncertain")
            await asyncio.sleep(0.08)
            self.assertEqual(self.read(run)["error"], "agy_rate")
        self.assertEqual(result["error"], "agy_rate")
        self.assertGreaterEqual(result["retry_at"], before + 31)
        self.assertNotIn("PRIVATE_MUST_NOT_LEAK", json.dumps(result))
        self.assertEqual(len(self.wire(method="session/prompt")), 1)

    async def test_quoted_notice_is_not_quota_and_empty_turn_without_evidence_fails(
        self,
    ):
        self.scenario("quoted_banner")
        task = self.create_task()
        run = self.queue(task)
        async with self.worker():
            result = await self.wait_state(run, "completed")
            self.assertIn("A quote:", result["report"]["summary"])
            self.assertNotIn("PRIVATE_THOUGHT", result["report"]["summary"])
            self.scenario("empty")
            empty = self.queue(task, "empty")
            self.assertEqual(
                (await self.wait_state(empty, "failed"))["error"], "agy_empty_reply"
            )

    async def test_incremental_tool_updates_do_not_index_an_unchanged_file(self):
        self.scenario("tool_patches")
        folder = self.store.settings.workspace / "deliveries"
        folder.mkdir()
        (folder / "unchanged.md").write_text("preexisting\n")
        run = self.queue(self.create_task())
        async with self.worker():
            result = await self.wait_state(run, "completed")
        report = result["report"]
        self.assertEqual(
            set(report["files"]), {"deliveries/agy-report.md", "deliveries/second.md"}
        )
        for item in report["produced_files"]:
            self.assertEqual(set(item["sources"]), {"agy", "workspace"})

    async def test_missing_marker_in_partial_replay_requires_private_scope(self):
        actor = "remote:fixture-creator"
        self.store.settings.oauth["creators"] = [actor]
        task = self.create_task(actor=actor)
        async with self.worker():
            first = self.queue(task, actor=actor)
            await self.wait_state(first, "completed")
            second = self.queue(task, "second", actor=actor)
            await self.wait_state(second, "completed")
            self.scenario("missing_replay")
            third = self.queue(task, "third", actor=actor)
            self.assertEqual(
                (await self.wait_state(third, "failed"))["error"], "unavailable"
            )
        self.assertEqual(len(self.wire(method="session/prompt")), 2)
