import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from PIL import Image
from test_workflow import restore_v7_scheduler

from bridge.assets import AssetPlan, outdir
from bridge.attachments import Attachments
from bridge.codex import Codex, RpcError, open_desktop_thread
from bridge.config import Settings
from bridge.domain import DESKTOP_QUEUE, DESKTOP_STOP_ACTION, OWNER, Fault
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.worker import Worker

FIXTURE_CLI = r"""
import json
import sys
import time
from pathlib import Path

root = Path(__file__).parent
with (root / "cli-calls.jsonl").open("a") as out:
    print(json.dumps({"args": sys.argv[1:], "cwd": str(Path.cwd())}), file=out)
mode = (root / "cli-mode").read_text()
thread = sys.argv[3]
if mode == "rejected":
    print(f"Error: failed to queue session message: thread/queue/add failed: "
          f"invalid thread-store request: no rollout found for thread id {thread} "
          "(code -32603)", file=sys.stderr)
    sys.exit(1)
if mode == "disconnected":
    print("Response lost after request. Private text: fixture-private-diagnostic",
          file=sys.stderr)
    sys.exit(1)
if mode == "timeout":
    time.sleep(30)
print(f"Queued message fixture-queue-id for thread {thread}.")
"""


class DesktopQueue(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bridge-desktop-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.codex_home)}))
        self.enterContext(patch("bridge.worker.sys", platform="test"))
        workspace = self.root / "workspace"
        workspace.mkdir()
        cli = self.root / "fixture codex"
        cli.write_text(f"#!{sys.executable}\n" + FIXTURE_CLI)
        cli.chmod(0o700)
        mirror = self.root / "mirror"
        mirror.mkdir()
        self.settings = Settings(
            workspace,
            self.root / "state",
            codex_desktop_cli=str(cli),
            drive_mirror_dir=mirror,
            macos_notifications=True,
        )
        self.store = Store(self.settings)
        self.tasks = Tasks(self.store)
        self.runs = Runs(self.store)
        self.sent_notices = asyncio.Queue()
        self.worker = Worker(self.store, notifier=self.sent_notices.put)
        self.thread_id = str(uuid4())
        self.turn_id = str(uuid4())
        self.turns = []
        self.rollout = None
        self.live = "notLoaded"
        self.unload_reads = None
        self.cwd = str(workspace)
        self.read_error = None
        self.api = Codex(self.settings)
        self.api.call = AsyncMock(side_effect=self.rpc)
        self.task = self.tasks.create(OWNER, "desktop fixture", "create")["task_id"]
        self.scenario("queued")

    def scenario(self, mode):
        (self.root / "cli-mode").write_text(mode)

    def wire(self):
        calls = self.root / "cli-calls.jsonl"
        return (
            [json.loads(line) for line in calls.read_text().splitlines()]
            if calls.exists()
            else []
        )

    def methods(self):
        return [call.args[0] for call in self.api.call.await_args_list]

    async def rpc(self, method, params):
        self.assertEqual(params["threadId"], self.thread_id)
        if method == "thread/read":
            if self.unload_reads is not None:
                self.unload_reads -= 1
                if self.unload_reads <= 0:
                    self.live = "notLoaded"
            return {
                "thread": {
                    "id": self.thread_id,
                    "cwd": self.cwd,
                    "path": str(self.rollout) if self.rollout else None,
                    "status": {"type": self.live},
                }
            }
        if method == "thread/unsubscribe":
            self.unload_reads = 2
            return {"status": "unsubscribed"}
        if method == "thread/turns/list":
            if self.read_error:
                raise self.read_error
            start = int(params["cursor"] or 0)
            end = start + params["limit"]
            entries = self.turns[start:end]
            if params["itemsView"] == "notLoaded":
                entries = [{"id": t["id"], "status": t["status"]} for t in entries]
            return {
                "data": entries,
                "nextCursor": str(end) if end < len(self.turns) else None,
            }
        self.fail(f"Desktop queue made an unexpected RPC: {method}")

    def bind(self, *, private=True, thread=None):
        thread = thread or self.thread_id
        if private:
            self.tasks.bind(OWNER, self.task, 0, thread, "bind")
        else:
            with self.store.tx() as db:
                Tasks.add_binding(db, self.task, 0, thread, False)

    def grant(self, actor=OWNER):
        permissions = [DESKTOP_QUEUE]
        if actor != OWNER:
            permissions.extend(["execute", "plan", "private_history"])
        self.tasks.grant(self.task, actor, permissions)

    def dispatch(
        self,
        *,
        runs=None,
        actor=OWNER,
        key="dispatch",
        body="Run GUI export",
        media=None,
    ):
        info = self.tasks.get(OWNER, self.task)
        return (runs or self.runs).dispatch(
            actor,
            self.task,
            info["plan"]["version"] if info["plan"] else 0,
            info["binding_version"],
            key,
            body,
            info["revision"],
            asset_plan=media,
            delivery_mode=DESKTOP_QUEUE,
        )["run_id"]

    def result(self, run):
        return self.runs.get(OWNER, run)

    async def poll_after_queue(self, run, elapsed):
        (receipt,) = [
            e for e in self.result(run)["events"] if e["kind"] == "desktop_queued"
        ]
        queued_at = datetime.fromisoformat(receipt["at"]).timestamp()
        with patch("bridge.worker.time", wraps=time) as clock:
            clock.time.return_value = queued_at + elapsed
            await self.worker.step(self.api)

    def wake_details(self, run):
        return [
            json.loads(e["detail"])
            for e in self.result(run)["events"]
            if e["kind"] == "desktop_wake"
        ]

    def turn(self, status, *, summary="fixture exported"):
        prompt = self.wire()[-1]["args"][-1]
        return {
            "id": self.turn_id,
            "status": status,
            "items": [
                {"type": "userMessage", "content": [{"type": "text", "text": prompt}]},
                {"type": "agentMessage", "text": summary},
            ],
        }

    @asynccontextmanager
    async def desktop_writer(self):
        lock = self.codex_home / "thread-writer-locks" / f"{self.thread_id}.lock"
        lock.parent.mkdir(exist_ok=True)
        lock.write_bytes(b"fixture writer lock")
        writer = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import fcntl, signal, sys\n"
            "with open(sys.argv[1], 'rb') as lock:\n"
            "    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print('locked', flush=True)\n"
            "    signal.pause()\n",
            str(lock),
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            self.assertEqual(
                await asyncio.wait_for(writer.stdout.readline(), 5), b"locked\n"
            )
            yield lock
        finally:
            with suppress(ProcessLookupError):
                writer.terminate()
            await writer.wait()

    def test_config_and_explicit_acl_are_required(self):
        self.bind()
        for actor in (OWNER, "remote:test:collaborator"):
            with (
                self.subTest(actor=actor),
                self.assertRaisesRegex(Fault, "unavailable"),
            ):
                if actor != OWNER:
                    self.tasks.grant(
                        self.task, actor, ["execute", "plan", "private_history"]
                    )
                self.dispatch(actor=actor)
        self.tasks.grant(
            self.task,
            "remote:test:collaborator",
            [DESKTOP_QUEUE, "plan", "private_history"],
        )
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.dispatch(actor="remote:test:collaborator")
        self.grant()
        disabled = Runs(Store(replace(self.settings, codex_desktop_cli=None)))
        with self.assertRaisesRegex(Fault, "desktop_queue_unconfigured"):
            self.dispatch(runs=disabled)
        self.assertEqual(self.tasks.get(OWNER, self.task)["runs"], [])
        self.assertEqual(self.wire(), [])
        with self.assertRaisesRegex(ValueError, "codex_desktop_cli"):
            replace(self.settings, codex_desktop_cli="codex")
        link = self.root / "workspace-cli"
        link.symlink_to(self.settings.workspace / "codex")
        with self.assertRaisesRegex(ValueError, "outside the workspace"):
            replace(self.settings, codex_desktop_cli=str(link))

    def test_requires_a_bound_uuid(self):
        self.grant()
        with self.assertRaisesRegex(Fault, "desktop_thread_required"):
            self.dispatch()
        self.bind(thread="not a session UUID")
        with self.assertRaisesRegex(Fault, "desktop_thread_required"):
            self.dispatch()

    def test_desktop_wake_config_defaults_to_true_and_requires_boolean(self):
        config = self.root / "fixture.toml"
        base = f'workspace = "{self.settings.workspace}"\nstate = "{self.settings.state}"\n'
        config.write_text(base)
        self.assertTrue(Settings.load(config).desktop_queue_wake)
        config.write_text(base + "desktop_queue_wake = false\n")
        self.assertFalse(Settings.load(config).desktop_queue_wake)
        config.write_text(base + 'desktop_queue_wake = "false"\n')
        with self.assertRaisesRegex(ValueError, "desktop_queue_wake"):
            Settings.load(config)

    def test_default_desktop_queue_config_is_opt_in_and_requires_boolean(self):
        config = self.root / "fixture.toml"
        base = f'workspace = "{self.settings.workspace}"\nstate = "{self.settings.state}"\n'
        for setting, expected in (("", False), (" = false", False), (" = true", True)):
            config.write_text(
                base + (f"default_desktop_queue{setting}\n" if setting else "")
            )
            self.assertIs(Settings.load(config).default_desktop_queue, expected)
        config.write_text(base + 'default_desktop_queue = "true"\n')
        with self.assertRaisesRegex(ValueError, "default_desktop_queue"):
            Settings.load(config)

    def test_default_desktop_queue_on_create_and_bind_requires_owner_and_cli(self):
        for default, cli, actor, executor, expected in (
            (True, self.settings.codex_desktop_cli, OWNER, "codex", True),
            (False, self.settings.codex_desktop_cli, OWNER, "codex", False),
            (True, None, OWNER, "codex", False),
            (True, self.settings.codex_desktop_cli, "creator", "codex", False),
            (True, self.settings.codex_desktop_cli, OWNER, "agy", False),
        ):
            with self.subTest(default=default, cli=cli, actor=actor, executor=executor):
                key = str(uuid4())
                settings = replace(
                    self.settings,
                    default_desktop_queue=default,
                    codex_desktop_cli=cli,
                    agy=("/fixture/agy", "acp", "--sandbox"),
                    oauth={"creators": ["creator"]} if actor != OWNER else {},
                )
                store = Store(settings)
                tasks = Tasks(store)
                task = tasks.create(actor, key, key, executor=executor)["task_id"]
                with store.tx(False) as db:
                    grants = db.execute(
                        "SELECT actor FROM grants WHERE task=? AND permission=?",
                        (task, DESKTOP_QUEUE),
                    ).fetchall()
                self.assertEqual(
                    [row["actor"] for row in grants], [actor] if expected else []
                )
                if actor == OWNER and executor == "codex":
                    existing = self.tasks.create(OWNER, key, key + "-existing")[
                        "task_id"
                    ]
                    thread = str(uuid4())
                    tasks.bind(OWNER, existing, 0, thread, key + "-bind")
                    with store.tx(False) as db:
                        runs = Runs(store)
                        args = (db, OWNER, existing, executor, thread, DESKTOP_QUEUE)
                        if expected:
                            runs.require_delivery(*args)
                        else:
                            with self.assertRaisesRegex(
                                Fault,
                                "unavailable" if cli else "desktop_queue_unconfigured",
                            ):
                                runs.require_delivery(*args)

    def test_desktop_requires_codex_executor(self):
        agy_settings = replace(self.settings, agy=("/fixture/agy", "acp", "--sandbox"))
        store = Store(agy_settings)
        tasks = Tasks(store)
        self.task = tasks.create(OWNER, "agy fixture", "agy", executor="agy")["task_id"]
        self.grant()
        with self.assertRaisesRegex(Fault, "executor_mismatch"):
            self.dispatch(runs=Runs(store))

    async def test_mcp_schema_and_delivery_result(self):
        self.bind()
        self.grant()
        mcp = create(self.store)
        tool = next(t for t in await mcp.list_tools() if t.name == "dispatch_plan")
        mode = tool.inputSchema["properties"]["delivery_mode"]
        self.assertEqual(mode["default"], "sandbox")
        self.assertEqual(set(mode["enum"]), {"sandbox", DESKTOP_QUEUE})
        request = dict(
            task_id=self.task,
            plan_version=0,
            binding_version=1,
            request_key="run",
            final_plan="Use the desktop UI",
            expected_revision=0,
            delivery_mode=DESKTOP_QUEUE,
        )
        queued = await mcp.call_tool("dispatch_plan", request)
        run = json.loads(queued[0].text)["run_id"]
        self.assertEqual(await mcp.call_tool("dispatch_plan", request), queued)
        for name, params in (("get_run", {}), ("wait_for_run", {"timeout_seconds": 0})):
            response = await mcp.call_tool(name, {"run_id": run, **params})
            self.assertEqual(json.loads(response[0].text)["delivery"], DESKTOP_QUEUE)
        with self.assertRaisesRegex(Fault, "key_conflict"):
            self.runs.dispatch(OWNER, self.task, 0, 1, "run", "Use the desktop UI", 0)
        with self.assertRaisesRegex(Fault, "delivery_conflict"):
            self.runs.dispatch(OWNER, self.task, 1, 1, "different")

    async def test_literal_cli_delivery_and_read_only_settlement(self):
        self.bind()
        self.grant()
        payload = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(payload, "PNG")
        attachment = Attachments(self.store).put(
            OWNER,
            self.task,
            "input.png",
            "image/png",
            base64.b64encode(payload.getvalue()).decode(),
            "image",
        )["attachment_id"]
        media = AssetPlan.model_validate(
            {
                "inputs": [
                    {"attachment_id": attachment, "instruction": "对照蓝色样图"}
                ],
                "outputs": [{"name": "checks.md", "source_ids": [attachment]}],
            }
        )
        body = '试验导出 "样本" \n字面量 $(printf unexpected) ; --resume'
        run = self.dispatch(body=body, media=media)
        await self.worker.step(self.api)
        (call,) = self.wire()
        self.assertEqual(call["cwd"], str(self.settings.state))
        self.assertEqual(
            call["args"][:-1], ["queue", "--thread", self.thread_id, "--message"]
        )
        prompt = call["args"][-1]
        self.assertTrue(prompt.startswith(f"[bridge-run {run}]\n"))
        self.assertIn(body, prompt)
        self.assertIn(str(outdir(self.settings.workspace, run)), prompt)
        self.assertIn("checks.md", prompt)
        self.assertIn("对照蓝色样图", prompt)
        self.assertIn(
            str(self.settings.state / "inputs" / (attachment + ".png")), prompt
        )
        queued = self.result(run)
        self.assertEqual(queued["state"], "running")
        receipt = next(e for e in queued["events"] if e["kind"] == "desktop_queued")
        self.assertEqual(
            json.loads(receipt["detail"]),
            {"message_id": "fixture-queue-id", "exit_code": 0},
        )

        self.read_error = RpcError({"code": -32603})
        await self.worker.step(self.api)
        self.read_error = None
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "running")
        self.assertIn("等待桌面轮次", self.result(run)["action"])
        self.turns.append(self.turn("inProgress"))
        await self.worker.step(self.api)
        self.assertEqual(self.live, "notLoaded")
        self.assertEqual(self.result(run)["state"], "running")
        self.assertIsNone(self.result(run)["action"])

        (self.settings.workspace / "fixture.moc3").write_bytes(b"isolated test")
        (outdir(self.settings.workspace, run) / "checks.md").write_text(
            "fixture checks"
        )
        self.turns[0]["status"] = "completed"
        await self.worker.step(self.api)
        result = self.result(run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["summary"], "fixture exported")
        self.assertEqual(
            [f["path"] for f in result["report"]["produced_files"]], ["fixture.moc3"]
        )
        self.assertEqual(result["report"]["attachments"][0]["source_ids"], [attachment])
        self.assertEqual(set(self.methods()), {"thread/read", "thread/turns/list"})
        self.assertEqual(len(self.wire()), 1)

        notification = asyncio.create_task(self.worker.notifications.run())
        try:
            notice = await asyncio.wait_for(self.sent_notices.get(), 2)
            self.assertEqual(
                (notice.run_id, notice.state, notice.summary),
                (run, "completed", "fixture exported"),
            )
        finally:
            notification.cancel()
            with suppress(asyncio.CancelledError):
                await notification

    async def test_unloads_private_backend_before_desktop_submission(self):
        self.bind()
        self.grant()
        self.live = "idle"
        run = self.dispatch()
        submit = self.api.queue_desktop

        async def check_unloaded(*args):
            self.assertEqual(self.live, "notLoaded")
            return await submit(*args)

        with patch.object(self.api, "queue_desktop", side_effect=check_unloaded):
            await self.worker.step(self.api)
        self.assertEqual(
            self.methods()[:3], ["thread/read", "thread/unsubscribe", "thread/read"]
        )
        self.turns.append(self.turn("completed"))
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "completed")
        self.assertEqual(self.methods().count("thread/unsubscribe"), 1)

    async def test_desktop_turn_observed_before_delay_does_not_wake(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        with (
            patch("bridge.worker.sys.platform", "darwin"),
            patch("bridge.codex.asyncio.create_subprocess_exec") as spawn,
        ):
            self.turns.append(self.turn("inProgress"))
            await self.poll_after_queue(run, 5)
            await self.poll_after_queue(run, 7)
        self.assertIsNone(self.result(run)["action"])
        spawn.assert_not_called()
        self.assertEqual(self.wake_details(run), [])
        self.assertEqual(len(self.wire()), 1)

    async def test_desktop_wakes_once_after_delay_even_across_worker_restart(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        child = Mock(returncode=0, wait=AsyncMock(return_value=0))
        with (
            patch("bridge.worker.sys.platform", "darwin"),
            patch(
                "bridge.codex.asyncio.create_subprocess_exec", return_value=child
            ) as spawn,
        ):
            await self.poll_after_queue(run, 5.9)
            spawn.assert_not_called()
            await self.poll_after_queue(run, 6)
            await self.poll_after_queue(run, 7)
            self.worker = Worker(Store(self.settings), notifier=self.sent_notices.put)
            await self.poll_after_queue(run, 8)
        spawn.assert_awaited_once_with(
            "/usr/bin/open",
            "-g",
            f"codex://threads/{self.thread_id}",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        child.wait.assert_awaited_once()
        self.assertEqual(self.wake_details(run), [{"result": "opened", "exit_code": 0}])
        self.assertEqual(self.result(run)["state"], "running")
        self.assertEqual(len(self.wire()), 1)

    async def test_desktop_wake_skips_non_macos_disabled_and_cancel_requested_runs(
        self,
    ):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        enabled = self.worker
        disabled = Store(replace(self.settings, desktop_queue_wake=False))
        with patch("bridge.codex.asyncio.create_subprocess_exec") as spawn:
            await self.poll_after_queue(run, 7)
            with patch("bridge.worker.sys.platform", "darwin"):
                self.worker = Worker(disabled, notifier=self.sent_notices.put)
                await self.poll_after_queue(run, 8)
                self.worker = enabled
                self.runs.cancel(OWNER, run, "cancel")
                await self.poll_after_queue(run, 9)
        spawn.assert_not_called()
        self.assertEqual(self.wake_details(run), [])
        self.assertEqual(self.result(run)["action"], DESKTOP_STOP_ACTION)
        self.assertEqual(len(self.wire()), 1)

    async def test_desktop_wake_failures_keep_waiting_for_the_original_queue_message(
        self,
    ):
        self.bind()
        self.grant()
        child = Mock(returncode=1, wait=AsyncMock(return_value=1))
        for raised, detail in (
            (None, {"result": "failed", "exit_code": 1}),
            (
                FileNotFoundError,
                {"result": "error", "exception_type": "FileNotFoundError"},
            ),
        ):
            with self.subTest(result=detail):
                self.turn_id = str(uuid4())
                run = self.dispatch(
                    key=f"dispatch-{detail['result']}", body=str(detail)
                )
                await self.worker.step(self.api)
                with (
                    patch("bridge.worker.sys.platform", "darwin"),
                    patch(
                        "bridge.codex.asyncio.create_subprocess_exec",
                        return_value=child,
                        side_effect=raised,
                    ) as spawn,
                ):
                    await self.poll_after_queue(run, 7)
                    await self.poll_after_queue(run, 8)
                spawn.assert_awaited_once()
                self.assertEqual(self.wake_details(run), [detail])
                result = self.result(run)
                self.assertEqual((result["state"], result["error"]), ("running", None))
                self.turns.insert(0, self.turn("completed"))
                await self.poll_after_queue(run, 9)
                self.assertEqual(self.result(run)["state"], "completed")
        self.assertEqual(len(self.wire()), 2)

    async def test_desktop_wake_timeout_kills_open_and_keeps_waiting(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        child = Mock(returncode=None)

        async def wait():
            if child.returncode is None:
                await asyncio.Future()
            return child.returncode

        child.wait = AsyncMock(side_effect=wait)
        child.kill.side_effect = lambda: setattr(child, "returncode", -9)
        with (
            patch("bridge.worker.sys.platform", "darwin"),
            patch("bridge.codex.DESKTOP_WAKE_TIMEOUT", 0.02),
            patch(
                "bridge.codex.asyncio.create_subprocess_exec", return_value=child
            ) as spawn,
        ):
            await self.poll_after_queue(run, 7)
            await self.poll_after_queue(run, 8)
        spawn.assert_awaited_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.await_count, 2)
        self.assertEqual(self.wake_details(run), [{"result": "timeout"}])
        self.assertEqual(self.result(run)["state"], "running")
        self.assertEqual(len(self.wire()), 1)

    async def test_desktop_wake_rejects_unsafe_thread_before_spawning_open(self):
        with patch("bridge.codex.asyncio.create_subprocess_exec") as spawn:
            for thread in (
                f"{self.thread_id}/../other",
                self.thread_id.replace("-", ""),
            ):
                with self.subTest(thread=thread), self.assertRaises(ValueError):
                    await open_desktop_thread(thread)
        spawn.assert_not_called()

    async def test_permissions_are_rechecked_at_submission(self):
        self.bind()
        actor = "remote:test:operator"
        self.grant(actor)
        run = self.dispatch(actor=actor)

        async def validate_then_revoke(thread):
            result = await self.rpc("thread/read", {"threadId": thread})
            self.tasks.grant(self.task, actor, ["execute", "plan", "private_history"])
            return result["thread"]

        with patch.object(self.api, "thread", side_effect=validate_then_revoke):
            await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "failed")
        self.assertEqual(self.result(run)["error"], "unavailable")
        self.assertEqual(self.wire(), [])

    async def test_does_not_queue_while_private_backend_still_owns_thread(self):
        self.bind()
        self.grant()
        self.live = "idle"
        run = self.dispatch()
        with (
            patch.object(self.api, "release", return_value="unsubscribed") as release,
            patch("bridge.worker.DESKTOP_RELEASE_WAIT", 0.02),
        ):
            await self.worker.step(self.api)
        release.assert_awaited_once_with(self.thread_id)
        result = self.result(run)
        self.assertEqual((result["state"], result["error"]), ("queued", "busy"))
        self.assertEqual(self.wire(), [])

    async def test_workspace_mismatch_fails_before_cli(self):
        self.bind()
        self.grant()
        self.cwd = str(self.root / "other-workspace")
        run = self.dispatch()
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["error"], "workspace_mismatch")
        self.assertEqual(self.wire(), [])

    async def test_interrupted_desktop_turn_holds_its_task_until_completion(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        self.turns.append(self.turn("interrupted", summary=""))

        async with self.desktop_writer():
            await self.worker.step(self.api)
            await self.worker.step(self.api)
            active = self.result(run)
            self.assertEqual(active["state"], "running")
            self.assertIsNone(active["report"])
            self.assertIsNone(active["action"])
            with self.assertRaisesRegex(Fault, "busy"):
                self.dispatch(key="followup", body="Run a follow-up plan")
            self.assertEqual([row["id"] for row in self.runs.claim_all()], [run])

            self.turns[0] = self.turn("completed")
            await self.worker.step(self.api)
            self.assertEqual(self.result(run)["state"], "completed")
            followup = self.dispatch(key="followup", body="Run a follow-up plan")
            self.assertEqual(self.result(followup)["state"], "queued")
            self.assertEqual([row["id"] for row in self.runs.claim_all()], [followup])
        self.assertEqual(len(self.wire()), 1)

    async def test_interrupted_desktop_turn_cancels_after_writer_exits(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        self.turns.append(self.turn("interrupted", summary=""))

        async with self.desktop_writer() as lock:
            await self.worker.step(self.api)
            self.assertEqual(self.result(run)["state"], "running")

        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "cancelled")
        self.assertEqual(self.runs.claim_all(), [])
        self.assertEqual(lock.read_bytes(), b"fixture writer lock")

    async def test_completion_before_writer_probe_wins_over_stale_interruption(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        self.turns.append(self.turn("interrupted", summary=""))
        locate = self.api.locate

        async def complete_after_read(*args, **kwargs):
            turn = await locate(*args, **kwargs)
            self.turns[0] = self.turn("completed")
            return turn

        with patch.object(self.api, "locate", side_effect=complete_after_read):
            await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "completed")

    async def test_rollout_abort_cancels_its_turn_while_writer_still_holds_lock(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        self.turns.append(self.turn("interrupted", summary=""))
        self.rollout = self.codex_home / f"rollout-{self.thread_id}.jsonl"
        with self.rollout.open("a") as rollout:
            for kind, turn_id in (
                ("task_started", self.turn_id),
                ("turn_aborted", str(uuid4())),
            ):
                record = {
                    "type": "event_msg",
                    "payload": {"type": kind, "turn_id": turn_id},
                }
                print(json.dumps(record), file=rollout)

        async with self.desktop_writer():
            await self.worker.step(self.api)
            self.assertEqual(self.result(run)["state"], "running")
            with self.rollout.open("a") as rollout:
                record = {
                    "type": "event_msg",
                    "payload": {"type": "turn_aborted", "turn_id": self.turn_id},
                }
                print(json.dumps(record), file=rollout)
            await self.worker.step(self.api)
            self.assertEqual(self.result(run)["state"], "cancelled")

    async def test_desktop_cancel_records_local_action_and_observes_interruption(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        cancelled = self.runs.cancel(OWNER, run, "cancel")
        self.assertEqual(cancelled["action"], DESKTOP_STOP_ACTION)
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["action"], DESKTOP_STOP_ACTION)
        self.turns.append(self.turn("inProgress"))
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "running")
        self.assertEqual(self.result(run)["action"], DESKTOP_STOP_ACTION)
        self.turns[0]["status"] = "interrupted"
        async with self.desktop_writer():
            await self.worker.step(self.api)
            self.assertEqual(self.result(run)["state"], "running")
            self.assertEqual(self.result(run)["action"], DESKTOP_STOP_ACTION)
            self.turns[0]["items"].append(
                {
                    "type": "userMessage",
                    "content": [{"type": "text", "text": "<turn_aborted>"}],
                }
            )
            await self.worker.step(self.api)
        result = self.result(run)
        self.assertEqual(result["state"], "cancelled")
        self.assertIn("cancel_requested", [e["kind"] for e in result["events"]])
        self.assertNotIn("turn/interrupt", self.methods())
        self.assertNotIn("thread/unsubscribe", self.methods())
        self.assertEqual(self.worker.notifications.claim().state, "cancelled")

    async def test_grace_survives_restart_and_late_turn_recovers(self):
        self.bind()
        self.grant()
        run = self.dispatch()
        await self.worker.step(self.api)
        self.worker = Worker(Store(self.settings), notifier=self.sent_notices.put)
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "running")
        with self.store.tx() as db:
            db.execute(
                "UPDATE events SET at='2000-01-01T00:00:00Z' WHERE run=? AND kind='desktop_queued'",
                (run,),
            )
        await self.worker.step(self.api)
        late = self.result(run)
        self.assertEqual(
            (late["state"], late["error"]), ("uncertain", "desktop_turn_unconfirmed")
        )
        self.assertIn("打开目标会话", late["action"])
        self.turns.append(self.turn("completed"))
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "completed")
        self.assertEqual(len(self.wire()), 1)

    async def test_only_hydrates_turns_newer_than_the_submission_anchor(self):
        self.bind()
        self.grant()
        self.turns = [
            {"id": str(uuid4()), "status": "completed", "items": []} for _ in range(180)
        ]
        run = self.dispatch()
        await self.worker.step(self.api)
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "running")
        self.assertTrue(
            all(
                c.args[1]["itemsView"] == "notLoaded"
                for c in self.api.call.await_args_list
                if c.args[0] == "thread/turns/list"
            )
        )
        self.api.call.reset_mock()
        self.worker = Worker(Store(self.settings), notifier=self.sent_notices.put)
        self.turns.insert(0, self.turn("completed"))
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "completed")
        self.assertEqual(
            [
                c.args[1]["itemsView"]
                for c in self.api.call.await_args_list
                if c.args[0] == "thread/turns/list"
            ],
            ["notLoaded", "full", "notLoaded"],
        )

    async def test_explicit_failure_can_resume_in_the_same_delivery_mode(self):
        self.bind()
        self.grant()
        self.scenario("rejected")
        run = self.dispatch()
        await self.worker.step(self.api)
        failed = self.result(run)
        self.assertEqual(
            (failed["state"], failed["error"]), ("failed", "desktop_queue_rejected")
        )
        failure = next(e for e in failed["events"] if e["kind"] == "rpc_error")
        self.assertEqual(json.loads(failure["detail"])["exit_code"], 1)
        self.tasks.grant(self.task, OWNER, [])
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.runs.resume(OWNER, run, 1, 1, "resume")
        self.grant()
        successor = self.runs.resume(OWNER, run, 1, 1, "resume")["run_id"]
        self.assertEqual(self.result(successor)["delivery"], DESKTOP_QUEUE)

    async def test_uncertain_cli_exit_is_not_replayed(self):
        self.bind()
        self.grant()
        self.scenario("disconnected")
        run = self.dispatch()
        await self.worker.step(self.api)
        pending = self.result(run)
        self.assertEqual(
            (pending["state"], pending["error"]),
            ("uncertain", "desktop_queue_unconfirmed"),
        )
        self.assertNotIn("fixture-private-diagnostic", str(pending["events"]))
        self.worker = Worker(Store(self.settings), notifier=self.sent_notices.put)
        await self.worker.step(self.api)
        self.assertEqual(self.runs.resume(OWNER, run, 1, 1, "continue")["run_id"], run)
        self.turns.append(self.turn("completed"))
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "completed")
        self.assertEqual(len(self.wire()), 1)

    async def test_timeout_is_unconfirmed_and_only_one_cli_invocation(self):
        self.bind()
        self.grant()
        self.scenario("timeout")
        run = self.dispatch()
        with patch("bridge.codex.DESKTOP_QUEUE_TIMEOUT", 1.5):
            await self.worker.step(self.api)
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["error"], "desktop_queue_unconfirmed")
        self.assertEqual(len(self.wire()), 1)

    async def test_desktop_completion_reuses_drive_policy(self):
        self.bind(private=False)
        self.grant()
        exports = self.settings.workspace / "deliveries"
        exports.mkdir()
        self.runs.drive.set_policy(OWNER, self.task, "auto", ["deliveries"])
        run = self.dispatch()
        await self.worker.step(self.api)
        (exports / "summary.md").write_text("# Report")
        Image.new("RGB", (2, 2), "blue").save(exports / "preview.png")
        self.turns.append(self.turn("completed"))
        await self.worker.step(self.api)
        result = self.result(run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["drive_mirror"]["state"], "pending")
        self.assertEqual(result["drive_mirror"]["selected"], 1)
        self.assertEqual(list(self.settings.drive_mirror_dir.iterdir()), [])

    async def test_private_desktop_context_blocks_automatic_publication(self):
        self.bind(private=False)
        self.grant()
        self.tasks.grant(self.task, "reader", ["read"])
        exports = self.settings.workspace / "deliveries"
        exports.mkdir()
        self.runs.drive.set_policy(OWNER, self.task, "auto", ["deliveries"])
        run = self.dispatch()
        await self.worker.step(self.api)
        Image.new("RGB", (2, 2), "blue").save(exports / "preview.png")
        turn = self.turn("completed")
        turn["items"].insert(
            1, {"type": "userMessage", "content": [{"type": "text", "text": "private"}]}
        )
        self.turns.append(turn)
        await self.worker.step(self.api)
        self.assertEqual(self.result(run)["state"], "completed")
        self.assertEqual(self.result(run)["drive_mirror"]["error"], "private")
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.runs.get("reader", run)

    async def test_sandbox_default_keeps_resume_and_workspace_write(self):
        self.bind()
        run = self.runs.dispatch(
            OWNER, self.task, 0, 1, "sandbox", "build a fixture", 0
        )["run_id"]
        api = Codex(self.settings)
        thread = {"id": self.thread_id, "cwd": self.cwd, "status": {"type": "idle"}}
        api.call = AsyncMock(
            side_effect=[
                {"thread": thread},
                {"thread": thread},
                {"turn": {"id": self.turn_id}},
            ]
        )
        await self.worker.step(api)
        self.assertEqual(self.result(run)["delivery"], "sandbox")
        self.assertEqual(
            [c.args[0] for c in api.call.await_args_list],
            ["thread/read", "thread/resume", "turn/start"],
        )
        params = api.call.await_args.args[1]
        self.assertEqual(params["approvalPolicy"], "never")
        self.assertEqual(params["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertFalse(params["sandboxPolicy"]["networkAccess"])
        self.assertEqual(self.wire(), [])

        turn = {"id": self.turn_id, "status": "interrupted", "items": []}
        api.call.reset_mock()
        api.call.side_effect = [
            {"thread": thread},
            {"data": [{"id": self.turn_id, "status": "interrupted"}]},
            {"data": [turn]},
            {"status": "unsubscribed"},
        ]
        async with self.desktop_writer():
            await self.worker.step(api)
        self.assertEqual(self.result(run)["state"], "cancelled")
        self.assertEqual(
            [c.args[0] for c in api.call.await_args_list],
            [
                "thread/read",
                "thread/turns/list",
                "thread/turns/list",
                "thread/unsubscribe",
            ],
        )

    async def test_extra_workspace_desktop_submission_and_restart_settlement(self):
        extra = self.root / "miniapp-map"
        cwd = extra / "packages"
        cwd.mkdir(parents=True)
        self.cwd = str(cwd)
        settings = replace(self.settings, extra_workspaces=(extra,))
        store = Store(settings)
        self.api = Codex(settings)
        self.api.call = AsyncMock(side_effect=self.rpc)
        self.bind()
        self.grant()
        media = AssetPlan(outputs=[{"name": "checks.md"}])
        run = self.dispatch(runs=Runs(store), media=media)
        await Worker(store).step(self.api)
        (wire,) = self.wire()
        self.assertEqual(wire["cwd"], str(cwd))
        output = outdir(extra, run)
        self.assertIn(str(output), wire["args"][-1])
        (output / "checks.md").write_text("# Validated\n")
        (cwd / "indexed.txt").write_text("extra output")
        (self.settings.workspace / "wrong.txt").write_text("unrelated change")
        self.turns.append(self.turn("completed"))

        successor = Codex(settings)
        successor.call = AsyncMock(side_effect=self.rpc)
        await Worker(Store(settings)).step(successor)
        result = self.result(run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["attachments"][0]["name"], "checks.md")
        self.assertEqual(
            [file["path"] for file in result["report"]["produced_files"]],
            ["packages/indexed.txt"],
        )

    async def test_extra_workspace_sandbox_uses_scoped_cwd_and_change_paths(self):
        extra = self.root / "gemini-gpt-mcp"
        cwd = extra / "src"
        cwd.mkdir(parents=True)
        settings = replace(self.settings, extra_workspaces=(extra,))
        store = Store(settings)
        self.bind()
        run = Runs(store).dispatch(
            OWNER, self.task, 0, 1, "sandbox-extra", "build a fixture", 0
        )["run_id"]
        api = Codex(settings)
        thread = {"id": self.thread_id, "cwd": str(cwd), "status": {"type": "idle"}}
        api.call = AsyncMock(
            side_effect=[
                {"thread": thread},
                {"thread": thread},
                {"turn": {"id": self.turn_id}},
            ]
        )
        await Worker(store).step(api)
        self.assertEqual(self.result(run)["state"], "running")
        (_, resume, start) = api.call.await_args_list
        self.assertEqual(
            (resume.args[0], start.args[0]), ("thread/resume", "turn/start")
        )
        for request in (resume, start):
            self.assertEqual(request.args[1]["cwd"], str(cwd))
        self.assertEqual(start.args[1]["sandboxPolicy"]["writableRoots"], [str(extra)])
        (cwd / "result.txt").write_text("output")
        (settings.workspace / "unrelated.txt").write_text("primary file")
        turn = {
            "id": self.turn_id,
            "status": "completed",
            "items": [
                {
                    "type": "fileChange",
                    "changes": [
                        {"path": "result.txt", "kind": {"type": "add"}},
                        {
                            "path": str(settings.workspace / "unrelated.txt"),
                            "kind": {"type": "add"},
                        },
                    ],
                }
            ],
        }
        api.call.side_effect = [
            {"thread": thread},
            {"data": [turn]},
            {"data": [turn]},
            {"status": "unsubscribed"},
        ]
        await Worker(Store(settings)).step(api)
        result = self.result(run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["files"], ["src/result.txt"])
        (file,) = result["report"]["produced_files"]
        self.assertEqual(
            (file["path"], file["sources"]), ("src/result.txt", ["codex", "workspace"])
        )

    async def test_running_worker_observes_dynamic_workspace_addition_and_removal(self):
        extra = self.root / "dynamic"
        extra.mkdir()
        worker = Worker(Store(self.settings))
        api = worker.adapter(self.settings)
        thread = {"id": self.thread_id, "cwd": str(extra), "status": {"type": "idle"}}
        api.call = AsyncMock(return_value={"thread": thread})
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            await api.thread(self.thread_id)
        self.store.add_workspace(extra)
        self.bind()
        run = self.runs.dispatch(
            OWNER, self.task, 0, 1, "sandbox-dynamic", "build a fixture", 0
        )["run_id"]
        api.call.side_effect = [
            {"thread": thread},
            {"thread": thread},
            {"turn": {"id": self.turn_id}},
        ]
        await worker.step(api)
        self.assertEqual(self.result(run)["state"], "running")
        self.assertEqual(
            api.call.await_args.args[1]["sandboxPolicy"]["writableRoots"], [str(extra)]
        )

        self.store.remove_workspace(extra)
        api.call.side_effect = None
        api.call.reset_mock()
        await worker.step(api)
        result = self.result(run)
        self.assertEqual(
            (result["state"], result["error"]), ("uncertain", "workspace_mismatch")
        )
        self.assertEqual([c.args[0] for c in api.call.await_args_list], ["thread/read"])

    async def test_sandbox_rejects_thread_cwd_link_outside_registered_roots(self):
        extra = self.root / "extra"
        foreign = self.root / "foreign"
        extra.mkdir()
        foreign.mkdir()
        shortcut = extra / "alias"
        shortcut.symlink_to(foreign)
        api = Codex(replace(self.settings, extra_workspaces=(extra,)))
        api.call = AsyncMock(
            return_value={
                "thread": {
                    "id": self.thread_id,
                    "cwd": str(shortcut),
                    "status": {"type": "idle"},
                }
            }
        )
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            await api.prepare(self.thread_id)
        self.assertEqual(
            [request.args[0] for request in api.call.await_args_list], ["thread/read"]
        )

    def test_v6_migration_preserves_sandbox_receipt(self):
        first = self.runs.dispatch(OWNER, self.task, 0, 0, "old", "sandbox fixture", 0)
        with self.store.tx() as db:
            restore_v7_scheduler(db)
            db.execute("ALTER TABLE runs DROP COLUMN delivery")
            db.execute("PRAGMA user_version=6")
        migrated = Runs(Store(self.settings))
        self.assertEqual(
            migrated.dispatch(OWNER, self.task, 0, 0, "old", "sandbox fixture", 0),
            first,
        )
        self.assertEqual(migrated.get(OWNER, first["run_id"])["delivery"], "sandbox")

    async def test_desktop_with_slow_poll_does_not_block_sandbox_or_slot_refill(self):
        self.bind()
        self.grant()
        desktop_run = self.dispatch()
        await self.worker.step(self.api)
        self.turns.append(self.turn("inProgress"))
        self.assertEqual(self.result(desktop_run)["state"], "running")

        sandbox_thread, next_thread = str(uuid4()), str(uuid4())
        sandbox_runs = []
        for name, thread in (("sandbox", sandbox_thread), ("next", next_thread)):
            task = self.tasks.create(OWNER, name, name)["task_id"]
            self.tasks.bind(OWNER, task, 0, thread, f"bind-{name}")
            sandbox_runs.append(
                self.runs.dispatch(OWNER, task, 0, 1, f"go-{name}", name, 0)["run_id"]
            )
        sandbox_run, next_run = sandbox_runs
        sandbox_turns = {}
        polling_desktop, release_desktop = asyncio.Event(), asyncio.Event()
        release_sandbox = asyncio.Event()

        async def rpc(method, params):
            thread = params["threadId"]
            if thread == self.thread_id:
                if method == "thread/turns/list":
                    polling_desktop.set()
                    await release_desktop.wait()
                return await self.rpc(method, params)
            self.assertIn(thread, (sandbox_thread, next_thread))
            if method in ("thread/read", "thread/resume"):
                return {
                    "thread": {
                        "id": thread,
                        "cwd": self.cwd,
                        "status": {
                            "type": "active" if thread in sandbox_turns else "idle"
                        },
                    }
                }
            if method == "turn/start":
                self.assertNotIn(thread, sandbox_turns)
                sandbox_turns[thread] = {
                    "id": str(uuid4()),
                    "status": "inProgress",
                    "items": [],
                }
                return {"turn": sandbox_turns[thread]}
            if method == "thread/turns/list":
                return {"data": [sandbox_turns[thread]], "nextCursor": None}
            if method == "thread/unsubscribe":
                if thread == sandbox_thread:
                    await release_sandbox.wait()
                return {"status": "unsubscribed"}
            self.fail(f"Unexpected RPC: {method}")

        @asynccontextmanager
        async def connected(settings, observe):
            self.api.reader = asyncio.get_running_loop().create_future()
            try:
                yield self.api
            finally:
                self.api.reader.cancel()

        async def wait_state(run, state):
            async with asyncio.timeout(4):
                while self.result(run)["state"] != state:
                    await asyncio.sleep(0.01)

        self.api.call.side_effect = rpc
        store = Store(replace(self.settings, max_concurrent_runs=2))
        worker = Worker(store, adapter=connected, notifier=self.sent_notices.put)
        with (
            patch("bridge.worker.RECONCILE_INTERVAL", 0.02),
            patch("bridge.codex.THREAD_UNSUBSCRIBE_TIMEOUT", 30),
        ):
            job = asyncio.create_task(worker.run())
            try:
                await asyncio.wait_for(polling_desktop.wait(), 4)
                await wait_state(sandbox_run, "running")
                self.assertEqual(self.result(next_run)["state"], "queued")

                sandbox_turns[sandbox_thread]["status"] = "completed"
                await wait_state(sandbox_run, "completed")
                await wait_state(next_run, "running")
                self.assertEqual(self.result(desktop_run)["state"], "running")
                self.assertEqual(
                    [
                        params["threadId"]
                        for method, params in (
                            call.args for call in self.api.call.await_args_list
                        )
                        if method == "thread/unsubscribe"
                    ],
                    [sandbox_thread],
                )
                release_sandbox.set()

                sandbox_turns[next_thread]["status"] = "completed"
                await wait_state(next_run, "completed")
                self.turns[0] = self.turn("completed")
                release_desktop.set()
                await wait_state(desktop_run, "completed")
            finally:
                job.cancel()
                with suppress(asyncio.CancelledError):
                    await job

    async def test_thread_locked_in_prepare_falls_back_to_desktop_queue_safely(self):
        from bridge.codex import RpcError

        locked = RpcError(
            {"code": -32600, "message": "thread already has an active writer"}
        )
        self.bind()
        self.grant()
        info = self.tasks.get(OWNER, self.task)
        run = self.runs.dispatch(
            OWNER,
            self.task,
            0,
            info["binding_version"],
            "fallback-prepare",
            "Run sandbox first",
            info["revision"],
            delivery_mode="sandbox",
        )["run_id"]
        with self.store.tx() as db:
            db.execute(
                "UPDATE runs SET state='dispatching',intent='prepare' WHERE id=?",
                (run,),
            )
            row = dict(db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone())
        self.worker.failure(row, locked)
        after = self.result(run)
        self.assertEqual(after["delivery"], DESKTOP_QUEUE)
        self.assertEqual(after["state"], "queued")
        self.assertIn("desktop_queue_fallback", [e["kind"] for e in after["events"]])

        # Submitting stage must stay uncertain (never double-submit).
        with self.store.tx() as db:
            db.execute(
                "UPDATE runs SET delivery='sandbox',state='dispatching',intent='submitting' WHERE id=?",
                (run,),
            )
            row = dict(db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone())
        self.worker.failure(row, locked)
        self.assertEqual(self.result(run)["state"], "uncertain")

        # Opted-out task must NOT auto-fallback.
        with self.store.tx() as db:
            db.execute("UPDATE runs SET state='cancelled' WHERE id=?", (run,))
            db.execute(
                "UPDATE tasks SET desktop_queue_opt_out=1 WHERE id=?", (self.task,)
            )
        info = self.tasks.get(OWNER, self.task)
        run2 = self.runs.dispatch(
            OWNER,
            self.task,
            info["plan"]["version"],
            info["binding_version"],
            "fallback-opted-out",
            "No fallback",
            info["revision"],
            delivery_mode="sandbox",
        )["run_id"]
        with self.store.tx() as db:
            db.execute(
                "UPDATE runs SET state='dispatching',intent='prepare' WHERE id=?",
                (run2,),
            )
            row2 = dict(db.execute("SELECT * FROM runs WHERE id=?", (run2,)).fetchone())
        self.worker.failure(row2, locked)
        self.assertEqual(self.result(run2)["state"], "failed")
        self.assertEqual(self.result(run2)["error"], "thread_locked")

    async def test_network_or_deploy_plan_auto_upgrades_to_desktop_queue(self):
        self.bind()
        self.grant()
        info = self.tasks.get(OWNER, self.task)
        run = self.runs.dispatch(
            OWNER,
            self.task,
            0,
            info["binding_version"],
            "auto-deploy",
            "推送远端分支并重启 PM2 服务",
            info["revision"],
            delivery_mode="sandbox",
        )["run_id"]
        result = self.result(run)
        self.assertEqual(result["delivery"], DESKTOP_QUEUE)
        self.assertIn("desktop_queue_auto", [e["kind"] for e in result["events"]])

        # Opted-out task stays in sandbox even for deploy plan.
        with self.store.tx() as db:
            db.execute("UPDATE runs SET state='cancelled' WHERE id=?", (run,))
            db.execute(
                "UPDATE tasks SET desktop_queue_opt_out=1 WHERE id=?", (self.task,)
            )
        info = self.tasks.get(OWNER, self.task)
        run2 = self.runs.dispatch(
            OWNER,
            self.task,
            info["plan"]["version"],
            info["binding_version"],
            "auto-deploy-optout",
            "git push origin main",
            info["revision"],
            delivery_mode="sandbox",
        )["run_id"]
        self.assertEqual(self.result(run2)["delivery"], "sandbox")
