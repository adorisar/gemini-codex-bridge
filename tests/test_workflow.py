import concurrent.futures
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bridge import produced_files
from bridge.admin import backup, resolve_stopped
from bridge.assets import AssetPlan, outdir
from bridge.codex import RpcError
from bridge.config import Settings
from bridge.domain import ACTIVE, OWNER, Fault
from bridge.drive_mirror import DriveMirror
from bridge.drive_publisher import DrivePublisher, publisher_lock
from bridge.history import History
from bridge.memory import Memory
from bridge.runs import Runs
from bridge.store import Store, uid
from bridge.tasks import Tasks
from bridge.worker import Worker


def restore_v11_schema(db):
    db.execute("DROP TABLE desktop_queue_defaults")
    db.execute("ALTER TABLE tasks DROP COLUMN desktop_queue_opt_out")


def restore_v7_scheduler(db):
    restore_v11_schema(db)
    db.execute("ALTER TABLE tasks DROP COLUMN workspace")
    db.execute("DROP TABLE custom_workspaces")
    db.execute("DROP TABLE project_links")
    db.execute("DROP TABLE projects")
    db.execute("DROP INDEX active_run_task")
    db.execute("DROP INDEX active_run_thread")
    db.execute("ALTER TABLE runs DROP COLUMN workspace_overlap")
    db.execute(
        f"CREATE UNIQUE INDEX one_active_run ON runs((1)) WHERE state IN {ACTIVE}"
    )
    db.execute("PRAGMA user_version=7")


class FixtureExecutor:
    def __init__(self, cwd):
        self.cwd = str(cwd)
        self.calls = 0
        self.after_accept = False
        self.start_error = None
        self.release_error = None
        self.turns = {}
        self.sent = []
        self.releases = []
        self.names = []
        self.archives = []

    async def new(self, *, cwd=None, model=None, reasoning_effort=None):
        return "thread-A"

    async def set_thread_name(self, thread, name):
        self.names.append((thread, name))

    async def archive_thread(self, thread):
        self.archives.append(thread)

    async def has_external_turns(self, thread, known):
        return False

    async def thread(self, thread, *, cache_rollout=True):
        return {"cwd": self.cwd, "status": {"type": "active"}}

    async def prepare(self, thread, *, expected_workspace=None):
        return self.cwd

    async def release(self, thread):
        self.releases.append(thread)
        if self.release_error:
            raise self.release_error
        return "unsubscribed"

    async def start(
        self,
        thread,
        run,
        plan,
        previous,
        inputs=(),
        *,
        cwd=None,
        model=None,
        reasoning_effort=None,
    ):
        if self.start_error:
            raise self.start_error
        self.calls += 1
        self.turns[run] = {"id": "turn-" + run, "status": "inProgress", "items": []}
        if self.after_accept:
            raise TimeoutError()
        return self.turns[run]["id"]

    async def locate(self, thread, run, turn):
        return self.turns.get(run)

    async def call(self, method, params):
        assert method == "turn/interrupt"
        for t in self.turns.values():
            if t["id"] == params["turnId"]:
                t["status"] = "interrupted"

    async def send(self, msg):
        self.sent.append(msg)


class Workflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        w = root / "work"
        w.mkdir()
        self.store = Store(Settings(w, root / "state"))
        self.tasks = Tasks(self.store)
        self.runs = Runs(self.store)
        self.worker = Worker(self.store)
        self.api = FixtureExecutor(self.store.settings.workspace)
        self.task = self.tasks.create(OWNER, "feature", "new")["task_id"]

    def dispatch(self):
        return self.runs.dispatch(
            OWNER, self.task, 0, 0, "go", "implement feature; verify tests", 0
        )["run_id"]

    def state(self, run):
        return self.runs.get(OWNER, run)["state"]

    async def step(self):
        await self.worker.step(self.api)

    def test_v16_migration_preserves_existing_task_and_run(self):
        run = self.dispatch()
        with self.store.tx() as db:
            db.execute("DROP TABLE runtime_settings")
            for table in ("tasks", "runs"):
                for column in ("model", "reasoning_effort"):
                    db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            db.execute("PRAGMA user_version=16")
        migrated = Store(self.store.settings)
        with migrated.tx(False) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
            task = db.execute(
                "SELECT name,model,reasoning_effort FROM tasks WHERE id=?", (self.task,)
            ).fetchone()
            self.assertEqual(tuple(task), ("feature", "", ""))
            row = db.execute(
                "SELECT task,state,model,reasoning_effort FROM runs WHERE id=?", (run,)
            ).fetchone()
            self.assertEqual(tuple(row), (self.task, "queued", "", ""))
        migrated.set_codex_defaults("custom", "max")
        self.assertEqual(
            Store(self.store.settings).codex_defaults(),
            {"model": "custom", "reasoning_effort": "max"},
        )

    def test_v7_running_and_queued_runs_survive_migration_and_claim_together(self):
        first = self.dispatch()
        self.runs.claim_all()
        self.worker.update(first, state="running", intent="accepted", thread="old")
        task = self.tasks.create(OWNER, "next", "next")["task_id"]
        second = self.runs.dispatch(OWNER, task, 0, 0, "next-run", "next", 0)["run_id"]
        with self.store.tx() as db:
            restore_v7_scheduler(db)

        migrated = Store(self.store.settings)
        self.assertEqual(
            [(r["id"], r["state"]) for r in Runs(migrated).claim_all()],
            [(first, "running"), (second, "dispatching")],
        )
        with migrated.tx(False) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
            self.assertEqual(
                [r[0] for r in db.execute("SELECT workspace_overlap FROM runs")], [1, 1]
            )

    def test_task_and_target_conflicts_are_excluded_from_claims_and_active_writes(self):
        for executor, target in (
            ("codex", "shared-codex"),
            ("agy", "agy:shared-acp"),
        ):
            with self.subTest(executor=executor):
                self.store = Store(
                    replace(self.store.settings, agy=("test-agy", "acp", "--sandbox"))
                )
                runs = Runs(self.store)
                tasks = [
                    Tasks(self.store).create(OWNER, name, name, executor)["task_id"]
                    for name in (target + "-first", target + "-other", target + "-free")
                ]
                first, same_task, same_thread, independent = [uid() for _ in range(4)]
                with self.store.tx() as db:
                    # Exercise the scheduler with persisted target aliases, independently
                    # of the stricter ownership checks enforced by the binding tools.
                    for run, task, thread, plan in (
                        (first, tasks[0], target, 1),
                        (same_task, tasks[0], target + "-different", 2),
                        (same_thread, tasks[1], target, 1),
                        (independent, tasks[2], "", 1),
                    ):
                        runs.insert(
                            db,
                            run,
                            task,
                            plan,
                            0,
                            thread,
                            0,
                            OWNER,
                            None,
                            executor=executor,
                            delivery="sandbox",
                        )
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    claims = [pool.submit(runs.claim_all) for _ in range(2)]
                    for claim in claims:
                        self.assertEqual(
                            {r["id"] for r in claim.result()}, {first, independent}
                        )
                self.assertEqual(self.state(same_task), "queued")
                self.assertEqual(self.state(same_thread), "queued")
                for blocked, column in ((same_task, "task"), (same_thread, "thread")):
                    with (
                        self.assertRaisesRegex(
                            sqlite3.IntegrityError, rf"runs\.{column}"
                        ),
                        self.store.tx() as db,
                    ):
                        db.execute(
                            "UPDATE runs SET state='dispatching' WHERE id=?", (blocked,)
                        )
                self.worker.update(first, state="uncertain")
                self.assertEqual(
                    {r["id"] for r in runs.claim_all()}, {first, independent}
                )
                with self.store.tx() as db:
                    runs.finish(db, runs.authorized(db, OWNER, first), "cancelled", {})
                    runs.finish(
                        db, runs.authorized(db, OWNER, independent), "cancelled", {}
                    )
                self.assertEqual(runs.claim_all(in_flight=(first,)), [])
                claimed = runs.claim_all()
                self.assertEqual({r["id"] for r in claimed}, {same_task, same_thread})
                with self.store.tx() as db:
                    for row in claimed:
                        runs.finish(db, row, "cancelled", {})

    def enable_drive(self):
        workspace = self.store.settings.workspace
        exports = workspace / "deliveries"
        exports.mkdir()
        drive = workspace.parent / "CodexOutputs"
        drive.mkdir()
        self.store = Store(replace(self.store.settings, drive_mirror_dir=drive))
        self.runs, self.worker = Runs(self.store), Worker(self.store)
        DriveMirror(self.store).set_policy(OWNER, self.task, "auto", ["deliveries"])
        return drive, exports

    async def test_drive_outbox_uses_scoped_outputs_and_never_calls_the_destination(
        self,
    ):
        drive, exports = self.enable_drive()
        media = AssetPlan.model_validate({"outputs": [{"name": "review.md"}]})
        run = self.runs.dispatch(
            OWNER,
            self.task,
            0,
            0,
            "go",
            "deliver two files",
            0,
            asset_plan=media,
        )["run_id"]
        self.assertEqual(
            self.runs.get(OWNER, run)["drive_mirror"], {"state": "waiting_run"}
        )
        await self.step()
        (outdir(self.store.settings.workspace, run) / "review.md").write_text(
            "# 评审\n"
        )
        (exports / "video.mp4").write_bytes(b"\0\0\0\x10ftypisom\0\0\0\0")
        (exports / "notes.md").write_text("not an explicit deliverable")
        (exports.parent / "outside.mp4").write_bytes(b"\0\0\0\x10ftypisom\0\0\0\0")
        self.api.turns[run]["status"] = "completed"
        with (
            patch(
                "bridge.drive_mirror.drive_root",
                side_effect=AssertionError("Drive I/O"),
            ),
            patch(
                "bridge.drive_publisher.DrivePublisher.process",
                side_effect=AssertionError("publisher ran"),
            ),
        ):
            await self.step()
            result = self.runs.get(OWNER, run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["drive_mirror"]["state"], "pending")
        self.assertEqual(result["drive_mirror"]["selected"], 2)
        self.assertEqual(
            result["drive_mirror"]["skipped"],
            [
                {"path": "deliveries/notes.md", "reason": "review_document"},
            ],
        )
        self.assertEqual(list(drive.iterdir()), [])
        publisher = DrivePublisher(self.store)
        with publisher_lock(self.store.settings):
            job = publisher.claim()
            self.assertEqual(job["id"], result["drive_mirror"]["publish_id"])
            publisher.process(job)
        state = self.runs.get(OWNER, run)["drive_mirror"]
        self.assertEqual(state["state"], "local_ready")
        self.assertEqual(
            [item["name"] for item in state["files"]], ["review.md", "video.mp4"]
        )
        self.assertTrue((drive / state["manifest_path"]).is_file())

    async def test_private_run_is_skipped_by_automatic_drive_publication(self):
        self.tasks.bind(OWNER, self.task, 0, "fixture-import", "import")
        drive, exports = self.enable_drive()
        run = self.runs.dispatch(
            OWNER,
            self.task,
            0,
            1,
            "dispatch",
            "synthetic private task",
            0,
        )["run_id"]
        await self.step()
        (exports / "private.mp4").write_bytes(b"\0\0\0\x10ftypisom\0\0\0\0")
        self.api.turns[run]["status"] = "completed"
        await self.step()
        status = self.runs.get(OWNER, run)["drive_mirror"]
        self.assertEqual((status["state"], status["error"]), ("skipped", "private"))
        self.assertIsNone(DrivePublisher(self.store).claim())
        self.assertEqual(list(drive.iterdir()), [])

    async def test_revoking_executor_blocks_queued_automatic_drive_copy(self):
        drive, exports = self.enable_drive()
        self.tasks.grant(self.task, "writer", ["plan", "execute"])
        run = self.runs.dispatch(
            "writer",
            self.task,
            0,
            0,
            "go",
            "synthetic work",
            0,
        )["run_id"]
        await self.step()
        (exports / "video.mp4").write_bytes(b"\0\0\0\x10ftypisom\0\0\0\0")
        self.api.turns[run]["status"] = "completed"
        await self.step()
        self.assertEqual(self.runs.get(OWNER, run)["drive_mirror"]["state"], "pending")
        self.tasks.grant(self.task, "writer", ["plan"])
        publisher = DrivePublisher(self.store)
        with publisher_lock(self.store.settings):
            publisher.process(publisher.claim())
        result = self.runs.get(OWNER, run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["drive_mirror"]["error"], "permission_revoked")
        self.assertEqual(list(drive.iterdir()), [])

    async def test_automatic_drive_does_not_rehydrate_an_offloaded_source(self):
        drive, exports = self.enable_drive()
        run = self.dispatch()
        await self.step()
        video = exports / "video.mp4"
        video.write_bytes(b"\0\0\0\x10ftypisom\0\0\0\0")
        self.api.turns[run]["status"] = "completed"
        await self.step()
        self.assertEqual(self.runs.get(OWNER, run)["drive_mirror"]["state"], "pending")
        inode = video.stat().st_ino
        real_open = os.open

        def guarded_open(path, flags, *args, **kwargs):
            self.assertNotEqual(path, video.name)
            return real_open(path, flags, *args, **kwargs)

        publisher = DrivePublisher(self.store)
        with (
            publisher_lock(self.store.settings),
            patch(
                "bridge.workspace_paths.is_dataless",
                side_effect=lambda s: s.st_ino == inode,
            ),
            patch.object(os, "open", side_effect=guarded_open),
        ):
            publisher.process(publisher.claim())
        self.assertEqual(self.runs.get(OWNER, run)["drive_mirror"]["error"], "dataless")
        self.assertEqual(list(drive.iterdir()), [])

    async def test_handoff_and_review(self):
        run = self.dispatch()
        await self.step()
        self.tasks.grant(self.task, "next", ["read", "history"])
        self.assertEqual(self.tasks.get("next", self.task)["runs"][0]["id"], run)
        self.assertEqual(self.dispatch(), run)
        self.api.turns[run].update(
            status="completed", items=[{"type": "agentMessage", "text": "verified"}]
        )
        await self.step()
        self.assertEqual(self.runs.get("next", run)["report"]["summary"], "verified")
        self.assertEqual(self.runs.get("next", run)["drive_mirror"], {"state": "off"})
        self.runs.review(OWNER, run, True, "verified", "review")
        self.assertEqual(self.tasks.get(OWNER, self.task)["phase"], "complete")
        self.tasks.grant(self.task, "next", [])
        with self.assertRaises(Fault):
            self.runs.get("next", run)

    async def test_lost_response_recovers_after_restart_without_resubmission(self):
        self.api.after_accept = True
        run = self.dispatch()
        await self.step()
        self.assertEqual(self.state(run), "uncertain")
        self.assertEqual(self.api.releases, [])
        self.worker = Worker(Store(self.store.settings))
        await self.step()
        self.assertEqual(self.state(run), "running")
        self.assertEqual(self.api.calls, 1)
        self.assertEqual(self.api.releases, [])
        self.assertEqual(self.tasks.get(OWNER, self.task)["binding_version"], 1)

    async def test_new_thread_name_uses_session_then_normalized_task_name(self):
        for session, name, expected in (
            (" 发布  验收 ", "任务", "发布 验收"),
            ("  ", "  首行\n" + "次" * 80, "首行 " + "次" * 57),
        ):
            with self.subTest(session=session):
                task = self.tasks.create(OWNER, name, name, session_name=session)[
                    "task_id"
                ]
                run = self.runs.dispatch(OWNER, task, 0, 0, uid(), "go", 0)["run_id"]
                with patch.object(self.api, "new", return_value=task):
                    await self.step()
                self.assertEqual(self.api.names[-1], (task, expected))
                self.api.turns[run]["status"] = "completed"
                await self.step()
                self.assertEqual(self.api.archives, [])

    async def test_private_binding_preserves_name_and_skips_auto_archive(self):
        task = self.tasks.create(OWNER, "one-off", "one-off", auto_archive=True)[
            "task_id"
        ]
        self.tasks.bind(OWNER, task, 0, "desktop", "bind")
        run = self.runs.dispatch(OWNER, task, 0, 1, "go", "build", 0)["run_id"]
        await self.step()
        self.api.turns[run]["status"] = "completed"
        await self.step()
        self.assertEqual(self.state(run), "completed")
        self.assertEqual(self.api.names, [])
        self.assertEqual(self.api.archives, [])

    async def test_auto_archive_only_after_successful_settlement_and_release(self):
        for status, expected, missing in (
            ("failed", "failed", False),
            ("interrupted", "cancelled", False),
            ("completed", "failed", True),
            ("completed", "completed", False),
        ):
            with self.subTest(status=status, expected=expected):
                task = self.tasks.create(OWNER, status, uid(), auto_archive=True)[
                    "task_id"
                ]
                run = self.runs.dispatch(
                    OWNER,
                    task,
                    0,
                    0,
                    uid(),
                    "go",
                    0,
                    asset_plan=AssetPlan(outputs=[{"name": "required.txt"}])
                    if missing
                    else None,
                )["run_id"]
                with patch.object(self.api, "new", return_value=task):
                    await self.step()
                self.assertNotIn(task, self.api.archives)
                self.api.turns[run]["status"] = status
                await self.step()
                await self.step()
                result = self.runs.get(OWNER, run)
                self.assertEqual(result["state"], expected)
                self.assertIn(task, self.api.releases)
                archived = expected == "completed"
                self.assertEqual(self.tasks.get(OWNER, task)["archived"], archived)
                self.assertEqual(self.api.archives.count(task), int(archived))
                self.assertEqual(
                    [e["kind"] for e in result["events"]].count("thread_archived"),
                    int(archived),
                )

    async def test_cosmetic_rpc_failures_preserve_turn_and_report(self):
        task = self.tasks.create(OWNER, "one-off", "one-off", auto_archive=True)[
            "task_id"
        ]
        run = self.runs.dispatch(OWNER, task, 0, 0, "go", "build", 0)["run_id"]
        with (
            patch.object(self.api, "set_thread_name", side_effect=RpcError({})),
            self.assertLogs("bridge.worker"),
        ):
            await self.step()
        self.assertEqual(self.state(run), "running")
        self.api.turns[run].update(
            status="completed", items=[{"type": "agentMessage", "text": "done"}]
        )

        observed = []

        async def archive(thread):
            observed.append(
                (
                    list(self.api.releases),
                    self.runs.get(OWNER, run)["report"]["summary"],
                )
            )
            raise RpcError({})

        with (
            patch.object(self.api, "archive_thread", side_effect=archive) as rpc,
            self.assertLogs("bridge.worker"),
        ):
            await self.step()
        rpc.assert_awaited_once_with("thread-A")
        self.assertEqual(observed, [(["thread-A"], "done")])
        result = self.runs.get(OWNER, run)
        self.assertEqual(
            (result["state"], result["report"]["summary"]), ("completed", "done")
        )
        self.assertNotIn(
            "thread_archived", [event["kind"] for event in result["events"]]
        )

    async def test_release_after_completed_report_is_committed(self):
        run = self.dispatch()
        await self.step()
        self.assertEqual(self.api.releases, [])
        self.api.turns[run].update(
            status="completed", items=[{"type": "agentMessage", "text": "finished"}]
        )
        observed = []

        async def release(thread):
            observed.append(self.runs.get(OWNER, run))
            return "unsubscribed"

        with patch.object(self.api, "release", side_effect=release) as unsubscribe:
            await self.step()
            await self.step()
        unsubscribe.assert_awaited_once_with("thread-A")
        (result,) = observed
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["summary"], "finished")

    async def test_release_failure_does_not_change_terminal_report(self):
        run = self.dispatch()
        await self.step()
        self.api.turns[run].update(
            status="completed", items=[{"type": "agentMessage", "text": "finished"}]
        )
        self.api.release_error = RpcError({"code": -32603})
        with self.assertLogs("bridge.worker", "WARNING") as logs:
            await self.step()
        self.assertIn("thread/unsubscribe failed", logs.output[0])
        self.assertIn("rpc_code=-32603", logs.output[0])
        result = self.runs.get(OWNER, run)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["report"]["summary"], "finished")
        self.assertNotIn("uncertain", [event["kind"] for event in result["events"]])
        self.assertEqual(self.runs.claim_all(), [])

    async def test_cancel_after_prepare_releases_thread_before_submitting(self):
        self.tasks.bind(OWNER, self.task, 0, "existing", "bind")
        run = self.runs.dispatch(OWNER, self.task, 0, 1, "go", "test", 0)["run_id"]

        async def cancel_after_prepare(thread, *, expected_workspace=None):
            self.runs.cancel(OWNER, run, "stop")
            return self.api.cwd

        with patch.object(
            self.api, "prepare", side_effect=cancel_after_prepare
        ) as prepare:
            await self.step()
        prepare.assert_awaited_once_with("existing", expected_workspace=None)
        self.assertEqual(self.state(run), "cancelled")
        self.assertEqual(self.api.calls, 0)
        self.assertEqual(self.api.releases, ["existing"])

    async def test_failed_preparation_releases_loaded_thread(self):
        for code, expected in (
            ("invalid", "failed"),
            ("memory_error", "waiting_memory"),
        ):
            with self.subTest(code=code):
                task = self.tasks.create(OWNER, code, f"task-{code}")["task_id"]
                self.tasks.bind(OWNER, task, 0, code, f"bind-{code}")
                run = self.runs.dispatch(OWNER, task, 0, 1, f"run-{code}", "test", 0)[
                    "run_id"
                ]
                with (
                    patch.object(
                        self.api, "prepare", wraps=self.api.prepare
                    ) as prepare,
                    patch(
                        "bridge.worker.assets.prepare", side_effect=Fault(code, "test")
                    ),
                ):
                    await self.step()
                prepare.assert_awaited_once_with(code, expected_workspace=None)
                self.assertEqual(self.state(run), expected)
                self.assertEqual(self.api.releases[-1], code)
        self.assertEqual(self.api.releases, ["invalid", "memory_error"])
        self.assertEqual(self.api.calls, 0)

    async def test_indexes_materialized_outputs_across_worker_restart(self):
        workspace = self.store.settings.workspace
        (workspace / "unrelated.md").write_text("unchanged")
        (workspace / "code.py").write_text("old")
        (workspace / "deleted.txt").write_text("old")
        run = self.dispatch()
        await self.step()
        self.worker = Worker(Store(self.store.settings))
        (workspace / "code.py").write_text("new value")
        (workspace / "deleted.txt").unlink()
        for name in ("render.png", "proof.mp4", "delivery.md", "certificate.pem"):
            (workspace / name).touch()
        (workspace / "linked.txt").symlink_to(workspace / "unrelated.md")
        self.api.turns[run].update(
            status="completed",
            items=[
                {
                    "type": "fileChange",
                    "changes": [
                        {
                            "path": str(workspace / "code.py"),
                            "kind": {"type": "update"},
                        },
                        {"path": "code.py", "kind": {"type": "update"}},
                        {"path": "deleted.txt", "kind": {"type": "delete"}},
                        {"path": "certificate.pem"},
                        {"path": "../outside.txt"},
                        {"path": "/outside.txt"},
                        {"path": "linked.txt"},
                    ],
                },
            ],
        )
        await self.step()
        result = self.runs.get(OWNER, run)["report"]
        paths = {entry["path"]: entry for entry in result["produced_files"]}
        self.assertEqual(
            set(paths), {"code.py", "render.png", "proof.mp4", "delivery.md"}
        )
        self.assertEqual(paths["code.py"]["sources"], ["codex", "workspace"])
        self.assertEqual(paths["code.py"]["change"], "modified")
        self.assertEqual(paths["proof.mp4"]["category"], "video")
        self.assertEqual(paths["render.png"]["category"], "image")
        self.assertEqual(paths["delivery.md"]["category"], "document")
        self.assertEqual(paths["delivery.md"]["change"], "added")
        self.assertFalse(result["produced_files_truncated"])
        with self.store.tx(False) as db:
            self.assertIsNone(
                db.execute(
                    "SELECT workspace_before FROM runs WHERE id=?", (run,)
                ).fetchone()[0]
            )

    async def test_concurrent_outputs_stay_with_their_run_after_the_other_settles(self):
        _, exports = self.enable_drive()
        workspace = self.store.settings.workspace
        other_root = workspace / "other-deliveries"
        other_root.mkdir()
        task = self.tasks.create(OWNER, "independent", "other")["task_id"]
        with self.store.tx() as db:
            Tasks.add_binding(db, task, 0, "thread-B", False)
        DriveMirror(self.store).set_policy(OWNER, task, "auto", ["other-deliveries"])
        first = self.runs.dispatch(
            OWNER,
            self.task,
            0,
            0,
            "go",
            "deliver",
            0,
            asset_plan=AssetPlan.model_validate({"outputs": [{"name": "review.md"}]}),
        )["run_id"]
        await self.step()
        second = self.runs.dispatch(OWNER, task, 0, 1, "second", "deliver", 0)["run_id"]
        await self.step()
        self.assertEqual(
            (self.state(first), self.state(second)), ("running", "running")
        )

        attachment = outdir(workspace, first) / "review.md"
        attachment.write_text("# review")
        first_file, second_file = exports / "first.mp4", other_root / "second.mp4"
        outside_root = exports / "written-by-second.mp4"
        for path in (first_file, second_file, outside_root):
            path.write_bytes(b"\0\0\0\x10ftypisom\0\0\0\0")

        def complete(run, *paths):
            self.api.turns[run].update(
                status="completed",
                items=[
                    {
                        "type": "fileChange",
                        "changes": [
                            {"path": str(path), "kind": {"type": "add"}}
                            for path in paths
                        ],
                    }
                ],
            )

        complete(second, second_file, outside_root)
        await self.step()
        second_result = self.runs.get(OWNER, second)
        self.assertEqual(second_result["drive_mirror"]["selected"], 1)
        self.assertEqual(
            {item["path"] for item in second_result["report"]["produced_files"]},
            {"other-deliveries/second.mp4", "deliveries/written-by-second.mp4"},
        )
        self.assertEqual(self.api.releases, ["thread-B"])
        self.assertEqual(self.state(first), "running")

        self.worker = Worker(Store(self.store.settings))
        complete(first, first_file)
        await self.step()
        result = self.runs.get(OWNER, first)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["drive_mirror"]["selected"], 2)
        report = result["report"]
        self.assertEqual(report["produced_files_scope"], "run_evidence")
        self.assertEqual(
            report["produced_files"][0]["attachment_id"],
            report["attachments"][0]["attachment_id"],
        )
        self.assertEqual(
            {item["path"]: item["sources"] for item in report["produced_files"]},
            {
                str(attachment.relative_to(workspace)): ["assets.outputs"],
                "deliveries/first.mp4": ["codex", "workspace"],
            },
        )
        self.assertEqual(self.api.releases, ["thread-B", "thread-A"])

    async def test_claim_during_settlement_drops_the_shared_workspace_diff(self):
        first = self.dispatch()
        await self.step()
        self.api.turns[first]["status"] = "completed"
        task = self.tasks.create(OWNER, "independent", "next-task")["task_id"]
        second = self.runs.dispatch(OWNER, task, 0, 0, "second", "fixture", 0)["run_id"]
        (active,) = self.runs.claim_all(codex_online=False)
        collect = produced_files.collect

        def during_scan(*args, **kwargs):
            if kwargs["include_workspace"]:
                self.runs.claim_all()
                (self.store.settings.workspace / "second.txt").write_text("new run")
            return collect(*args, **kwargs)

        with patch.object(produced_files, "collect", side_effect=during_scan) as scan:
            await self.worker.reconcile(self.api, active)
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(self.state(second), "dispatching")
        report = self.runs.get(OWNER, first)["report"]
        self.assertEqual(report["produced_files_scope"], "run_evidence")
        self.assertEqual(report["produced_files"], [])

    async def test_two_unbound_tasks_start_in_distinct_threads(self):
        first = self.dispatch()
        task = self.tasks.create(OWNER, "independent", "next-task")["task_id"]
        second = self.runs.dispatch(OWNER, task, 0, 0, "second", "fixture", 0)["run_id"]
        with patch.object(
            self.api, "new", side_effect=["first-thread", "second-thread"]
        ):
            await self.step()
        self.assertEqual(
            (self.state(first), self.state(second)), ("running", "running")
        )
        with self.store.tx(False) as db:
            self.assertEqual(
                {row[0] for row in db.execute("SELECT thread FROM runs")},
                {"first-thread", "second-thread"},
            )

    async def test_partial_quota_two_resumes_make_one_successor(self):
        run = self.runs.dispatch(
            OWNER,
            self.task,
            0,
            0,
            "go",
            "test",
            0,
            model="GPT6.2ASTRA",
            reasoning_effort="XHIGH",
        )["run_id"]
        await self.step()
        self.api.turns[run].update(
            status="failed",
            error={"codexErrorInfo": "usageLimitExceeded"},
            items=[{"type": "fileChange", "changes": [{"path": "file.txt"}]}],
        )
        await self.step()
        self.assertEqual(self.runs.get(OWNER, run)["report"]["files"], ["file.txt"])
        self.assertEqual(self.api.releases, ["thread-A"])
        with concurrent.futures.ThreadPoolExecutor() as pool:
            rows = list(
                pool.map(lambda i: self.runs.resume(OWNER, run, 1, 1, str(i)), range(6))
            )
        self.assertEqual(len({r["run_id"] for r in rows}), 1)
        with self.store.tx(False) as db:
            child = db.execute(
                "SELECT model,reasoning_effort FROM runs WHERE parent=?", (run,)
            ).fetchone()
            self.assertEqual(tuple(child), ("gpt-6.2-astra", "xhigh"))
        await self.step()
        self.assertEqual(self.api.calls, 2)

    async def test_explicit_pre_turn_rejection_retains_run_id(self):
        self.tasks.bind(OWNER, self.task, 0, "existing", "bind")
        run = self.runs.dispatch(OWNER, self.task, 0, 1, "go", "test", 0)["run_id"]
        self.api.start_error = RpcError(
            {
                "data": {
                    "codexErrorInfo": "usageLimitExceeded",
                    "turnCreated": False,
                    "resetsAt": 123,
                }
            }
        )
        await self.step()
        self.assertEqual(self.state(run), "waiting_quota")
        self.assertEqual(self.runs.get(OWNER, run)["retry_at"], 123)
        self.assertEqual(self.api.releases, ["existing"])
        self.api.start_error = None
        self.assertEqual(self.runs.resume(OWNER, run, 1, 1, "continue")["run_id"], run)
        await self.step()
        self.assertEqual(self.state(run), "running")

    async def test_new_run_retries_without_binding_to_unloaded_empty_thread(self):
        run = self.dispatch()
        self.api.start_error = RpcError(
            {"data": {"codexErrorInfo": "usageLimitExceeded", "turnCreated": False}}
        )
        with patch.object(
            self.api, "new", side_effect=["unwritten", "retry"]
        ) as allocate:
            await self.step()
            self.assertEqual(self.state(run), "waiting_quota")
            self.assertEqual(self.tasks.get(OWNER, self.task)["binding_version"], 0)
            self.assertEqual(self.api.releases, ["unwritten"])
            self.api.start_error = None
            self.assertEqual(
                self.runs.resume(OWNER, run, 1, 0, "continue")["run_id"], run
            )
            await self.step()
        self.assertEqual(allocate.await_count, 2)
        self.assertEqual(self.state(run), "running")
        with self.store.tx(False) as db:
            bound = db.execute("SELECT thread FROM bindings WHERE task=?", (self.task,))
            self.assertEqual([row[0] for row in bound], ["retry"])

    async def test_unknown_429_requires_reconciliation(self):
        run = self.dispatch()
        self.api.start_error = RpcError({"code": 429, "message": "429"})
        await self.step()
        await self.step()
        self.assertEqual(self.state(run), "uncertain")
        with self.assertRaises(Fault):
            self.tasks.bind(OWNER, self.task, 1, "new", "bind")
        resolve_stopped(self.store, run, "operator verified backend stopped")
        self.assertEqual(self.state(run), "cancelled")

    async def test_cancellation_and_waiting_question(self):
        run = self.dispatch()
        await self.step()
        self.worker.observe(
            {
                "id": 42,
                "method": "item/tool/requestUserInput",
                "params": {
                    "threadId": "thread-A",
                    "turnId": "turn-" + run,
                    "questions": [{"id": "choice", "question": "Which file?"}],
                },
            }
        )
        await self.step()
        self.assertEqual(self.state(run), "waiting_input")
        q = self.worker.interactions.list()[0]
        self.worker.interactions.answer(q["id"], {"choice": "a.txt"})
        await self.step()
        self.assertEqual(self.api.sent[0]["id"], 42)
        self.runs.cancel(OWNER, run, "stop")
        await self.step()
        await self.step()
        self.assertEqual(self.state(run), "cancelled")
        self.assertEqual(self.api.releases, ["thread-A"])

    async def test_question_received_before_turn_start_receipt_waits_for_its_turn(self):
        run = self.dispatch()
        original_start = self.api.start

        async def start(*args, **kwargs):
            turn = await original_start(*args, **kwargs)
            self.worker.observe(
                {
                    "id": 42,
                    "method": "item/tool/requestUserInput",
                    "params": {
                        "threadId": "thread-A",
                        "turnId": turn,
                        "questions": [{"id": "which", "question": "Which file?"}],
                    },
                }
            )
            await self.worker.deliver_codex_inputs(self.api)
            self.assertEqual(self.api.sent, [])
            self.worker.update(run, intent="accepted", turn=turn)
            await self.worker.deliver_codex_inputs(self.api)
            self.assertEqual(self.api.sent, [])
            return turn

        with patch.object(self.api, "start", side_effect=start):
            await self.step()
        await self.step()
        self.assertEqual(self.state(run), "waiting_input")
        self.assertEqual(self.worker.interactions.list()[0]["run"], run)

    async def test_new_draft_does_not_change_in_flight_plan(self):
        run = self.dispatch()
        await self.step()
        self.tasks.save(OWNER, self.task, 1, "plan v2", "v2", plan=True)
        self.api.turns[run]["status"] = "completed"
        await self.step()
        self.assertEqual(self.tasks.get(OWNER, self.task)["phase"], "planning")
        with self.assertRaises(Fault):
            self.runs.review(OWNER, run, True, "", "accept-old")

    async def test_idempotency_conflicts_and_queue_revocation(self):
        self.tasks.grant(self.task, "guest", ["execute", "plan"])
        run = self.runs.dispatch("guest", self.task, 0, 0, "go", "test", 0)["run_id"]
        with self.assertRaises(Fault):
            self.runs.dispatch("guest", self.task, 0, 0, "go", "different", 0)
        self.tasks.grant(self.task, "guest", [])
        await self.step()
        self.assertEqual(self.state(run), "failed")
        self.assertEqual(self.api.calls, 0)

    async def test_shared_thread_link_resolves_only_current_readable_task(self):
        thread = "01a00000-0000-7000-8000-000000000001"
        link = "codex://threads/" + thread
        self.tasks.bind(OWNER, self.task, 0, thread, "bind")
        self.tasks.grant(self.task, "reader", ["read"])
        for ref in (link, thread, self.task):
            opened = self.tasks.get("reader", ref)
            self.assertEqual(
                (opened["task_id"], opened["binding_version"]), (self.task, 1)
            )
        with self.assertRaisesRegex(Fault, "unavailable"):
            await History(self.store).read("reader", link, 1, None, True)
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.tasks.get("stranger", link)
        self.tasks.grant(self.task, "reader", [])
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.tasks.get("reader", link)
        self.tasks.bind(OWNER, self.task, 1, "new-thread", "rebind")
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.tasks.get(OWNER, link)

    async def test_rebind_private_history_and_stale_cursor(self):
        self.tasks.bind(OWNER, self.task, 0, "existing", "bind")
        self.tasks.grant(self.task, "guest", ["execute", "plan", "history"])
        with self.assertRaises(Fault):
            self.runs.dispatch("guest", self.task, 0, 1, "go", "test", 0)
        history = History(self.store)
        token = history.encode(["guest", self.task, 1, False], "p2")
        with self.assertRaises(Fault):
            history.decode(["guest", self.task, 2, False], token)
        self.tasks.grant(self.task, "guest", ["private_history", "plan", "execute"])
        run = self.runs.dispatch("guest", self.task, 0, 1, "go", "test", 0)["run_id"]
        self.runs.cancel(OWNER, run, "stop")
        self.tasks.bind(OWNER, self.task, 1, "other", "bind2")
        with self.assertRaises(Fault):
            self.runs.resume("guest", run, 1, 1, "continue")

    async def test_memory_review_and_backup(self):
        memory = Memory(self.store)
        candidate = memory.propose(
            OWNER,
            self.task,
            "decision",
            "observed evidence",
            "2026-12-01T10:00:00Z",
            "mem",
        )
        self.assertIsNone(memory.candidate(candidate["decision_id"])["receipt"])
        target = Path(self.tmp.name) / "backup.db"
        backup(self.store, target)
        with sqlite3.connect(target) as db:
            self.assertEqual(
                db.execute("select count(*) from decisions").fetchone()[0], 1
            )

    async def test_foreign_turn_requires_explicit_private_scope(self):
        from unittest.mock import AsyncMock

        run = self.dispatch()
        await self.step()
        self.api.turns[run].update(status="completed")
        await self.step()
        self.tasks.grant(self.task, "editor", ["plan", "execute"])
        new = self.runs.dispatch("editor", self.task, 1, 1, "v2", "second plan", 1)[
            "run_id"
        ]
        self.api.has_external_turns = AsyncMock(return_value=True)
        await self.step()
        self.assertEqual(self.state(new), "failed")
        self.assertEqual(self.api.calls, 1)
        with self.assertRaises(Fault):
            self.runs.get("editor", new)

    async def test_saved_plan_pagination_and_illegal_transition(self):
        for i in range(25):
            self.tasks.save(OWNER, self.task, i, str(i), f"cp{i}", plan=False)
        first = self.tasks.checkpoints(OWNER, self.task)
        second = self.tasks.checkpoints(OWNER, self.task, first["next_before"])
        self.assertEqual(len(first["items"]) + len(second["items"]), 25)
        run = self.runs.dispatch(OWNER, self.task, 0, 0, "write", "v1", 25)["run_id"]
        self.assertEqual(self.tasks.plan(OWNER, self.task, 1)["body"], "v1")
        with self.assertRaises(sqlite3.IntegrityError), self.store.tx() as db:
            db.execute("UPDATE runs SET state='completed' WHERE id=?", (run,))

    async def test_noop_replay_after_first_automatic_binding(self):
        run = self.dispatch()
        await self.step()
        again = self.runs.dispatch(
            OWNER, self.task, 0, 0, "lost-key", "implement feature; verify tests", 0
        )
        self.assertEqual(run, again["run_id"])

    async def test_required_memory_outage_pauses_before_submission(self):
        from unittest.mock import AsyncMock, patch

        run = self.runs.dispatch(OWNER, self.task, 0, 0, "go", "task", 0, ["doc1"])[
            "run_id"
        ]
        await self.step()
        self.assertEqual(self.state(run), "waiting_memory")
        self.assertEqual(self.api.calls, 0)
        self.assertEqual(self.api.releases, [])
        self.runs.resume(OWNER, run, 1, 0, "continue")
        with patch(
            "bridge.worker.Memory.call",
            new=AsyncMock(return_value={"summary": "verified", "superseded": False}),
        ):
            await self.step()
        self.assertEqual(self.state(run), "running")

    async def test_attachments_remain_task_scoped_through_backup(self):
        from bridge.attachments import Attachments

        files = Attachments(self.store)
        saved = files.put(
            OWNER, self.task, "sample.md", "text/markdown", "aGVsbG8=", "upload"
        )
        other = self.tasks.create(OWNER, "another", "task2")["task_id"]
        with self.assertRaises(Fault):
            files.get(OWNER, other, saved["attachment_id"])
        self.assertEqual(
            files.get(OWNER, self.task, saved["attachment_id"])["data_base64"],
            "aGVsbG8=",
        )
        self.assertEqual(
            self.tasks.get(OWNER, self.task)["attachments"][0]["hash"], saved["sha256"]
        )
        target = Path(self.tmp.name) / "snapshot.db"
        backup(self.store, target)
        with sqlite3.connect(target) as db:
            self.assertEqual(
                db.execute("select data from attachments").fetchone()[0], b"hello"
            )

    async def test_automatic_upstream_retry_does_not_start_another_turn(self):
        run = self.dispatch()
        await self.step()
        self.worker.observe(
            {
                "method": "error",
                "params": {
                    "threadId": "thread-A",
                    "turnId": "turn-" + run,
                    "willRetry": True,
                    "error": {"codexErrorInfo": "rateLimitExceeded"},
                },
            }
        )
        await self.step()
        info = self.runs.get(OWNER, run)
        self.assertEqual(info["failure"]["retry_owner"], "executor")
        self.assertEqual(self.api.calls, 1)
        self.api.turns[run].update(status="completed")
        await self.step()
        self.assertEqual(self.state(run), "completed")

    async def test_declared_reset_time_blocks_premature_resume(self):
        import time

        run = self.dispatch()
        self.api.start_error = RpcError(
            {
                "data": {
                    "codexErrorInfo": "usageLimitExceeded",
                    "turnCreated": False,
                    "resetsAt": time.time() + 600,
                }
            }
        )
        await self.step()
        with self.assertRaisesRegex(Fault, "quota_wait"):
            self.runs.resume(OWNER, run, 1, 0, "early")
        self.assertEqual(self.state(run), "waiting_quota")
