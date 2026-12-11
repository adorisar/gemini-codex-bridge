import asyncio
import json
import tempfile
import unittest
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.notifications import MacOSNotifier, RunNotice
from bridge.runs import Runs
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.worker import Worker


class RunObservation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        workspace = root / "work"
        workspace.mkdir()
        self.load(Settings(workspace, root / "state"))

    def load(self, settings, notifier=None):
        self.store = Store(settings)
        self.tasks = Tasks(self.store)
        self.runs = Runs(self.store)
        self.worker = Worker(self.store, notifier=notifier)

    def queue(self, name, *, private=False):
        task = self.tasks.create(OWNER, name, f"create-{name}")["task_id"]
        if private:
            self.tasks.bind(OWNER, task, 0, "private-fixture", "bind-fixture")
        run = self.runs.dispatch(
            OWNER, task, 0, int(private), f"run-{name}", "fixture plan", 0
        )["run_id"]
        return task, run

    def begin(self, name):
        _, run = self.queue(name)
        (active,) = self.runs.claim_all()
        self.assertEqual(active["id"], run)
        return active

    async def test_wait_for_run_returns_terminal_event_before_timeout(self):
        active = self.begin("terminal")
        run = active["id"]
        self.worker.update(run, state="running", intent="accepted")
        loop = asyncio.get_running_loop()
        sampled = asyncio.Event()
        snapshot = self.runs.snapshot

        def signal_snapshot(*args):
            result = snapshot(*args)
            loop.call_soon_threadsafe(sampled.set)
            return result

        with patch.object(self.runs, "snapshot", side_effect=signal_snapshot):
            wait = asyncio.create_task(self.runs.wait_for_run(OWNER, run))
            await asyncio.wait_for(sampled.wait(), 2)
            self.assertFalse(wait.done())
            self.worker.finish(active, "completed", {"summary": "done"})
            result = await asyncio.wait_for(wait, 2)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["summary"], "done")
        self.assertFalse(result.get("timed_out", False))
        self.assertEqual([e["kind"] for e in result["events"]], ["completed"])
        self.assertEqual(result["event_cursor"], result["events"][0]["seq"])

    async def test_wait_does_not_treat_older_events_as_progress_and_times_out(self):
        active = self.begin("quiet")
        run = active["id"]
        original = self.runs.get(OWNER, run)
        quiet = await self.runs.wait_for_run(OWNER, run, timeout_seconds=1)
        self.assertEqual(quiet["state"], "dispatching")
        self.assertEqual(quiet["events"], [])
        self.assertEqual(quiet["event_cursor"], original["events"][-1]["seq"])
        self.assertIs(quiet["timed_out"], True)
        self.assertIn("event_cursor", quiet["hint"])
        self.assertTrue(original.keys() <= quiet.keys())

        with self.store.tx() as db:
            self.store.event(db, active["task"], run, "updated")
        observed = await asyncio.wait_for(
            self.runs.wait_for_run(OWNER, run, after_event=quiet["event_cursor"]), 2
        )
        self.assertEqual([event["kind"] for event in observed["events"]], ["updated"])
        self.assertFalse(observed.get("timed_out", False))

    async def test_wait_returns_actionable_state_without_new_events(self):
        active = self.begin("quota")
        run = active["id"]
        self.worker.update(run, state="waiting_quota", intent="none")
        cursor = self.runs.get(OWNER, run)["events"][-1]["seq"]
        result = await asyncio.wait_for(
            self.runs.wait_for_run(OWNER, run, timeout_seconds=600, after_event=cursor),
            2,
        )
        self.assertEqual(result["state"], "waiting_quota")
        self.assertEqual(result["events"], [])
        self.assertFalse(result.get("timed_out", False))

    async def test_wait_checks_task_and_private_history_permissions(self):
        task, run = self.queue("private", private=True)
        with self.assertRaisesRegex(Fault, "unavailable"):
            await self.runs.wait_for_run("reader", run, 0)
        self.tasks.grant(task, "reader", ["read"])
        with self.assertRaisesRegex(Fault, "unavailable"):
            await self.runs.wait_for_run("reader", run, 0)
        self.tasks.grant(task, "reader", ["read", "private_history"])
        self.assertTrue((await self.runs.wait_for_run("reader", run, 0))["timed_out"])

    def test_notification_cursor_covers_states_and_survives_reopen(self):
        old = self.begin("old")
        self.worker.finish(old, "completed", {"summary": "old completion"})
        self.assertIsNone(self.worker.notifications)
        send = AsyncMock()
        self.load(replace(self.store.settings, macos_notifications=True), send)
        relay = self.worker.notifications
        self.assertIsNone(relay.claim())

        quota = self.begin("quota")
        self.worker.update(
            quota["id"], state="waiting_quota", intent="none", action="补充额度"
        )
        first = relay.claim()
        self.assertEqual((first.state, first.summary), ("waiting_quota", "补充额度"))
        self.assertIsNone(relay.claim())

        review = self.begin("review")
        self.worker.update(review["id"], state="running", intent="accepted")
        self.worker.update(review["id"], state="waiting_input", action="选择方案")
        second = relay.claim()
        self.assertEqual(
            (second.task_name, second.state, second.run_id),
            ("review", "waiting_input", review["id"]),
        )
        self.worker.finish(review, "completed", {"summary": "通过\n两项验证"})
        third = relay.claim()
        self.assertEqual((third.state, third.summary), ("completed", "通过 两项验证"))
        failure = self.begin("failure")
        self.worker.finish(failure, "failed", {}, "dependency", "检查依赖")
        fourth = relay.claim()
        self.assertEqual((fourth.state, fourth.summary), ("failed", "检查依赖"))
        self.assertEqual(
            [item.seq for item in (first, second, third, fourth)],
            sorted({item.seq for item in (first, second, third, fourth)}),
        )

        self.load(self.store.settings, send)
        self.assertIsNone(self.worker.notifications.claim())

    async def test_notification_sender_can_block_or_fail_without_holding_worker(self):
        received = asyncio.Queue()
        release = asyncio.Event()

        async def send(notice):
            received.put_nowait(notice)
            if notice.state == "completed":
                await release.wait()
                raise OSError("test notification failure")

        self.load(replace(self.store.settings, macos_notifications=True), send)
        active = self.begin("completed")
        self.worker.finish(active, "completed", {"summary": "已写入报告"})
        relay = asyncio.create_task(self.worker.notifications.run())
        try:
            with self.assertLogs("bridge.notifications", "WARNING"):
                notice = await asyncio.wait_for(received.get(), 2)
                self.assertEqual(notice.run_id, active["id"])
                self.assertEqual(
                    self.runs.get(OWNER, notice.run_id)["state"], "completed"
                )
                next_run = self.begin("next")
                self.worker.finish(next_run, "failed", {}, "dependency", "缺少依赖")
                release.set()
                second = await asyncio.wait_for(received.get(), 3)
            self.assertEqual((second.run_id, second.state), (next_run["id"], "failed"))
        finally:
            relay.cancel()
            with suppress(asyncio.CancelledError):
                await relay
        self.assertIsNone(self.worker.notifications.claim())

    async def test_macos_sender_passes_literal_arguments_to_bundled_helper(self):
        executable = Path("/fixture app/Contents/MacOS/gpt-supervisor")
        sender = MacOSNotifier(replace(self.store.settings, macos_notifier=executable))
        child = SimpleNamespace(
            communicate=AsyncMock(return_value=(None, b"")), returncode=0
        )
        with patch(
            "bridge.notifications.asyncio.create_subprocess_exec",
            AsyncMock(return_value=child),
        ) as spawn:
            await sender(
                RunNotice(
                    25, "fixture-run", 'test "$(literal)"', "completed", "summary"
                )
            )
        self.assertEqual(
            spawn.await_args.args,
            (
                str(executable),
                "--notify-run",
                "run-event-fixture-run-25",
                '已完成 · test "$(literal)"',
                "run_id: fixture-run\nsummary",
            ),
        )
        self.assertEqual(spawn.await_args.kwargs["stderr"], asyncio.subprocess.PIPE)
        self.assertEqual(
            spawn.await_args.kwargs["env"]["GCB_NOTIFICATION_RUN_ID"], "fixture-run"
        )

    async def test_macos_sender_preserves_session_name_codex_title_and_gemini_source(
        self,
    ):
        self.load(replace(self.store.settings, macos_notifications=True))
        task, run = self.queue("原任务", private=True)
        self.tasks.update_session(
            OWNER, task, session_name="棋盘主开发", source_chat="@宝石原型图"
        )
        (active,) = self.runs.claim_all()
        self.worker.finish(active, "completed", {"summary": "验收通过"})
        codex = self.store.settings.state.parent / "codex"
        codex.mkdir()
        (codex / "session_index.jsonl").write_text(
            json.dumps({"id": "private-fixture", "thread_name": "Codex\n棋盘开发"})
            + "\n"
        )
        with patch.dict("os.environ", {"CODEX_HOME": str(codex)}):
            notice = self.worker.notifications.claim()
        child = SimpleNamespace(
            communicate=AsyncMock(return_value=(None, b"")), returncode=0
        )
        with patch(
            "bridge.notifications.asyncio.create_subprocess_exec",
            AsyncMock(return_value=child),
        ) as spawn:
            await MacOSNotifier(self.store.settings)(notice)
        self.assertEqual(
            spawn.await_args.args[-2:],
            (
                "已完成 · 棋盘主开发",
                f"Codex「Codex 棋盘开发」 · ← Gemini「@宝石原型图」\nrun_id: {run}\n验收通过",
            ),
        )

    async def test_macos_sender_logs_truncated_stderr_on_failure(self):
        sender = MacOSNotifier(self.store.settings)
        diagnostic = "notification authorization not granted: authorizationStatus=1"
        details = "错误" * 200
        stderr = f"{diagnostic}\n{details}\n".encode()
        child = SimpleNamespace(
            communicate=AsyncMock(return_value=(None, stderr)), returncode=1
        )
        with (
            patch(
                "bridge.notifications.asyncio.create_subprocess_exec",
                return_value=child,
            ),
            self.assertLogs("bridge.notifications", "WARNING") as logs,
        ):
            await sender(RunNotice(15, "fixture-run", "fixture", "completed", "摘要"))
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            [
                "macOS notification 15 exited with status 1: "
                + f"{diagnostic} {details}"[:300]
            ],
        )
