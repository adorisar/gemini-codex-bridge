import json
import shutil
import subprocess
import tempfile
import unittest
import zlib
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx
from mcp.server.fastmcp.exceptions import ToolError

from bridge.config import Settings
from bridge.domain import OWNER, Fault, digest
from bridge.history import History
from bridge.result_files import ResultFiles
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.web_entry import make_app
from bridge.worker import Worker
from bridge.worktree import create_worktree, remove_worktree


@unittest.skipUnless(shutil.which("git"), "requires Git")
class TaskWorktrees(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "--initial-branch=main", "--template=")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.org")
        self.git("config", "commit.gpgsign", "false")
        self.commit(self.repo, "file.txt", "original\n")
        self.store = Store(
            Settings(
                self.repo,
                self.root / "state",
                agy=("fixture-agy", "acp", "--sandbox"),
                codex_desktop_cli=shutil.which("git"),
                default_desktop_queue=True,
            )
        )
        self.tasks = Tasks(self.store)
        self.runs = Runs(self.store)
        self.files = ResultFiles(self.store)

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()

    def commit(self, cwd, path, content):
        (cwd / path).write_text(content)
        self.git("add", "--", path, cwd=cwd)
        self.git("commit", "-m", "Edit " + path, cwd=cwd)

    def task(self, name, **options):
        task = self.tasks.create(OWNER, name, name, use_worktree=True, **options)[
            "task_id"
        ]
        tree = self.tasks.get(OWNER, task)["worktree"]
        return task, Path(tree["path"])

    def dispatch(self, task, delivery_mode="sandbox"):
        return self.runs.dispatch(
            OWNER,
            task,
            0,
            0,
            task,
            "Implement and verify",
            0,
            delivery_mode=delivery_mode,
        )["run_id"]

    def test_non_git_rejected_and_normal_task_receipt_unchanged(self):
        other_workspace = self.root / "other_workspace"
        other_workspace.mkdir()
        self.store.add_workspace(other_workspace)
        with self.assertRaisesRegex(Fault, "git_unavailable"):
            self.task("invalid", workspace=str(other_workspace))
        self.assertEqual(self.tasks.find(OWNER, "invalid"), [])
        self.assertFalse((self.root / ".gpt-worktrees").exists())
        created = self.tasks.create(OWNER, "ordinary", "key")
        self.assertEqual(
            self.tasks.create(OWNER, "ordinary", "key", use_worktree=False), created
        )
        task = created["task_id"]
        self.assertIsNone(self.tasks.get(OWNER, task)["worktree"])
        self.assertIsNone(self.tasks.find(OWNER, "ordinary")[0]["worktree"])
        self.assertIsNone(self.tasks.worktree_status(OWNER, task))
        with self.store.tx(False) as db:
            self.assertEqual(
                db.execute(
                    "SELECT fingerprint FROM receipts WHERE key='key'"
                ).fetchone()[0],
                digest(["create", "ordinary"]),
            )
        self.assertEqual(self.store.workspaces, (self.repo, other_workspace))

    def test_readonly_worktree_container_blocks_creation_and_post_merge_cleanup(self):
        root = self.root / ".gpt-worktrees"
        root.mkdir()
        self.store.add_workspace(root)
        self.store.set_workspace_mode(root, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.task("isolated")
        self.store.set_workspace_mode(root, "rw")
        task, path = self.task("isolated")
        self.commit(path, "checked.txt", "done")
        self.tasks.merge_worktree(OWNER, task, cleanup=False)
        self.store.set_workspace_mode(root, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.tasks.merge_worktree(OWNER, task)
        self.assertTrue(path.exists())

    async def test_paired_owner_can_dispatch_after_external_context_detection(self):
        store = Store(
            replace(
                self.store.settings,
                oauth={"mode": "local", "issuer": "https://example.org"},
            )
        )
        actor = store.settings.web_owner
        tasks, runs = Tasks(store), Runs(store)
        parent = tasks.create(actor, "parent", "parent")["task_id"]
        for mode in ("sandbox", "desktop_queue"):
            child = tasks.create(
                actor, mode, mode, parent_task_id=parent, session_role="subagent"
            )["task_id"]
            thread = str(uuid4())
            with store.tx() as db:
                Tasks.add_binding(db, child, 0, thread, private=False)
            run = runs.dispatch(
                actor, child, 0, 1, "go-" + mode, "plan", 0, delivery_mode=mode
            )["run_id"]
            current = next(r for r in runs.claim_all() if r["id"] == run)
            api = SimpleNamespace(
                thread=AsyncMock(
                    return_value={
                        "cwd": str(self.repo),
                        "status": {"type": "notLoaded"},
                    }
                ),
                prepare=AsyncMock(return_value=str(self.repo)),
                has_external_turns=AsyncMock(return_value=True),
                latest_turn=AsyncMock(return_value=""),
                start=AsyncMock(return_value="turn"),
                queue_desktop=AsyncMock(return_value={"message_id": "sent"}),
            )
            self.assertTrue(await Worker(store).dispatch(api, current))
            self.assertEqual(runs.get(actor, run)["state"], "running")
            self.assertTrue(current["private"])
            tasks.grant(child, "reader", ["read"])
            with self.assertRaisesRegex(Fault, "unavailable"):
                runs.get("reader", run)
            with store.tx() as db:
                runs.finish(db, current, "completed", {})
        outsider = "other:creator"
        store.settings.oauth["creators"] = [outsider]
        with self.assertRaisesRegex(Fault, "unavailable"):
            tasks.create(
                outsider,
                "denied",
                "denied",
                parent_task_id=parent,
                session_role="subagent",
            )

    async def test_subagent_review_merge_and_workspace_permissions(self):
        parent = self.tasks.create(OWNER, "main", "main")["task_id"]
        options = {
            "parent_task_id": parent,
            "session_role": "subagent",
            "auto_archive": True,
        }
        self.store.set_workspace_mode(self.repo, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.task("child", **options)
        self.store.set_workspace_mode(self.repo, "rw")
        task, path = self.task("child", **options)
        self.commit(path, "syntax.js", "const checked = true;")
        mcp = create(self.store)
        check = await mcp.call_tool(
            "run_workspace_check",
            {"task_id": task, "command": "node --check syntax.js"},
        )
        self.assertEqual(json.loads(check[0].text)["exit_code"], 0)
        tools = {
            t.name: t for t in await create(self.store, read_only=True).list_tools()
        }
        self.assertTrue(tools["collect_subagent_results"].annotations.readOnlyHint)
        run = self.dispatch(task)
        (current,) = self.runs.claim_all()
        with self.store.tx() as db:
            binding = Tasks.add_binding(db, task, 0, "test-thread", False)
            db.execute(
                "UPDATE runs SET thread='test-thread', binding=? WHERE id=?",
                (binding, run),
            )
        current.update(thread="test-thread", binding=binding, workspace=path)
        self.assertFalse(
            await Worker(self.store).settle(
                current, "completed", {"summary": "ready"}, {"syntax.js": "add"}
            )
        )
        self.assertFalse(self.tasks.get(OWNER, task)["archived"])
        rollup = await mcp.call_tool(
            "collect_subagent_results", {"parent_task_id": parent}
        )
        child = json.loads(rollup[0].text)["subagents"][0]
        self.assertEqual(
            (child["phase"], child["worktree_state"], child["changed_files"]),
            ("review", "active", ["syntax.js"]),
        )
        self.store.set_workspace_mode(self.repo, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.tasks.merge_worktree(OWNER, task)
        self.assertFalse((self.repo / "syntax.js").exists())
        self.store.set_workspace_mode(self.repo, "rw")
        self.tasks.merge_worktree(OWNER, task, cleanup=False)
        self.assertFalse(self.tasks.get(OWNER, task)["archived"])
        with patch("bridge.tasks.Codex", autospec=True) as codex:
            result = self.tasks.merge_worktree(OWNER, task)
            self.assertTrue(result["cleaned_up"])
            self.assertTrue(self.tasks.get(OWNER, task)["archived"])
            codex.return_value.__aenter__.return_value.archive_thread.assert_awaited_once_with(
                "test-thread"
            )

    def test_parallel_branches_no_ff_and_squash_cleanup(self):
        first, path1 = self.task("first")
        second, path2 = self.task("second")
        self.assertEqual(path1, self.root / ".gpt-worktrees" / "repo" / first[:8])
        self.assertEqual(
            self.tasks.create(OWNER, "first", "first", use_worktree=True),
            {"task_id": first},
        )
        self.assertIn(path1, self.store.workspaces)
        self.assertEqual(self.store.match_workspace(path2 / "src"), path2)
        self.commit(path1, "first.txt", "first\n")
        self.commit(path2, "second.txt", "second\n")
        self.assertFalse((path2 / "first.txt").exists())
        self.assertFalse((self.repo / "first.txt").exists())
        self.assertEqual(
            self.tasks.worktree_status(OWNER, first),
            {
                "branch": "wt/" + first[:8],
                "base": "main",
                "path": str(path1),
                "state": "active",
                "exists": True,
                "dirty_files": 0,
                "ahead_commits": 1,
            },
        )
        no_ff = self.tasks.merge_worktree(
            OWNER, first, commit_message="Integrate first"
        )
        self.assertEqual(
            self.git("show", "-s", "--format=%s", no_ff["merge_commit"]),
            "Integrate first",
        )
        self.assertEqual(
            len(self.git("show", "-s", "--format=%P", no_ff["merge_commit"]).split()), 2
        )
        squash = self.tasks.merge_worktree(
            OWNER, second, "squash", commit_message="Integrate second"
        )
        self.assertEqual(
            self.git("show", "-s", "--format=%P", squash["merge_commit"]),
            no_ff["merge_commit"],
        )
        self.assertEqual(
            self.git("show", "-s", "--format=%s", squash["merge_commit"]),
            "Integrate second",
        )
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        for result, task, path in ((no_ff, first, path1), (squash, second, path2)):
            self.assertFalse(result["auto_committed"])
            self.assertTrue(result["cleaned_up"])
            self.assertFalse(path.exists())
            self.assertIsNone(self.store.match_workspace(path))
            self.assertEqual(self.tasks.worktree_status(OWNER, task)["state"], "merged")
            self.assertEqual(self.tasks.merge_worktree(OWNER, task), result)

    def test_ff_only_explicit_base_and_retained_checkout(self):
        self.git("branch", "release")
        task, path = self.task("feature", base_branch="release")
        self.commit(path, "feature.txt", "feature\n")
        with self.assertRaisesRegex(Fault, "release 分支"):
            self.tasks.merge_worktree(OWNER, task, "ff-only")
        self.git("switch", "release")
        tip = self.git("rev-parse", "HEAD", cwd=path)
        merged = self.tasks.merge_worktree(OWNER, task, "ff-only", cleanup=False)
        self.assertEqual(merged["merge_commit"], tip)
        self.assertTrue(path.is_dir())
        self.assertEqual(self.tasks.remove_worktree(OWNER, task)["state"], "removed")
        self.assertFalse(path.exists())
        custom = create_worktree(self.repo, "custom", branch="feature/custom")
        self.assertEqual(
            self.git("branch", "--show-current", cwd=custom.path), "feature/custom"
        )
        remove_worktree(custom)

    def test_dirty_worktree_dirty_main_and_active_run_block_operations(self):
        task, path = self.task("busy")
        (path / "draft.txt").touch()
        self.assertEqual(self.tasks.worktree_status(OWNER, task)["dirty_files"], 1)
        with self.assertRaisesRegex(
            Fault, "conflict: worktree 有未提交文件，请先 commit"
        ):
            self.tasks.merge_worktree(OWNER, task, auto_commit=False)
        with self.assertRaisesRegex(Fault, "invalid"):
            self.tasks.merge_worktree(OWNER, task, auto_commit=1)
        (path / "draft.txt").unlink()
        (self.repo / "local draft.txt").write_text("main WIP")
        with self.assertRaisesRegex(
            Fault, r"conflict: 主仓库有未提交文件.*local draft\.txt"
        ):
            self.tasks.merge_worktree(OWNER, task)
        self.assertEqual((self.repo / "local draft.txt").read_text(), "main WIP")
        (self.repo / "local draft.txt").unlink()
        run = self.dispatch(task)
        with self.assertRaisesRegex(Fault, "busy"):
            self.tasks.remove_worktree(OWNER, task)
        self.runs.claim_all()
        Worker(self.store).update(run, state="running")
        with self.assertRaisesRegex(Fault, "busy"):
            self.tasks.merge_worktree(OWNER, task)
        with self.assertRaisesRegex(Fault, "busy"):
            self.tasks.commit_worktree(OWNER, task)
        with self.assertRaisesRegex(Fault, "busy"):
            self.tasks.remove_worktree(OWNER, task, force=True)

    def test_no_ff_and_squash_conflicts_abort_and_leave_main_clean(self):
        for strategy in ("no-ff", "squash"):
            with self.subTest(strategy=strategy):
                task, path = self.task(strategy)
                self.commit(path, "file.txt", strategy + " branch\n")
                self.commit(self.repo, "file.txt", strategy + " main\n")
                before = self.git("rev-parse", "HEAD")
                result = self.tasks.merge_worktree(OWNER, task, strategy)
                self.assertEqual(result["conflict_files"], ["file.txt"])
                self.assertEqual(result["state"], "conflict")
                self.assertIsNone(result["merge_commit"])
                self.assertEqual(self.git("rev-parse", "HEAD"), before)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(
                    (self.repo / "file.txt").read_text(), strategy + " main\n"
                )
                self.assertFalse((self.repo / ".git" / "MERGE_HEAD").exists())
                self.assertFalse((self.repo / ".git" / "SQUASH_MSG").exists())
                self.assertEqual(self.store.match_workspace(path), path)
                self.assertEqual(
                    self.tasks.worktree_status(OWNER, task)["state"], "conflict"
                )
                with self.store.tx(False) as db:
                    event = db.execute(
                        "SELECT detail FROM events WHERE task=? AND kind='worktree_conflict'",
                        (task,),
                    ).fetchone()
                    self.assertEqual(
                        json.loads(event[0])["conflict_files"], ["file.txt"]
                    )

    def test_ff_only_divergence_is_clean_failure(self):
        task, path = self.task("diverged")
        self.commit(path, "feature.txt", "feature\n")
        self.commit(self.repo, "main.txt", "trunk\n")
        before = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(Fault, "git_failed"):
            self.tasks.merge_worktree(OWNER, task, "ff-only")
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.tasks.worktree_status(OWNER, task)["state"], "active")

    def test_cleanup_requires_force_for_dirty_files_and_unmerged_commits(self):
        task, path = self.task("discard")
        self.commit(path, "task.txt", "committed\n")
        with self.assertRaisesRegex(Fault, "未合并提交"):
            self.tasks.remove_worktree(OWNER, task)
        (path / "task.txt").write_text("dirty\n")
        with self.assertRaisesRegex(Fault, "未提交文件"):
            self.tasks.remove_worktree(OWNER, task)
        cleaned = self.tasks.remove_worktree(OWNER, task, force=True)
        self.assertEqual(cleaned["state"], "removed")
        self.assertEqual(self.tasks.remove_worktree(OWNER, task), cleaned)
        self.assertFalse(path.exists())
        self.assertIsNone(self.store.match_workspace(path))
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            self.dispatch(task)

    def test_auto_commit_merges_dirty_worktree_and_cleans_ignored_artifacts(self):
        self.commit(self.repo, ".gitignore", "node_modules/\n")
        task, path = self.task("ignored")
        output = path / "node_modules/pkg/index.js"
        output.parent.mkdir(parents=True)
        output.touch()
        (path / "file.txt").unlink()
        (path / "feature.txt").write_text("feature\n")
        # An empty repository-level value masks any global user.name.
        self.git("config", "user.name", "")
        result = self.tasks.merge_worktree(OWNER, task)
        self.assertTrue(result["auto_committed"])
        self.assertTrue(result["cleaned_up"])
        self.assertFalse(path.exists())
        self.assertEqual(result["merge_commit"], self.git("rev-parse", "main"))
        self.assertEqual(result["source_commit"], self.git("rev-parse", "main^2"))
        self.assertEqual(
            self.git("show", "-s", "--format=%an <%ae> %s", "main^2"),
            f"gptjimi <test@example.org> chore(worktree): save wt/{task[:8]}",
        )
        self.assertEqual((self.repo / "feature.txt").read_text(), "feature\n")
        self.assertFalse((self.repo / "file.txt").exists())
        self.assertEqual(self.git("ls-files", "node_modules"), "")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_cleanup_retry_preserves_new_work_after_merge(self):
        task, path = self.task("retained")
        self.commit(path, "feature.txt", "merged\n")
        self.tasks.merge_worktree(OWNER, task, "squash", cleanup=False)
        (path / "followup.txt").write_text("new work")
        dirty = self.tasks.merge_worktree(OWNER, task)
        self.assertEqual(dirty["cleanup_error"]["code"], "conflict")
        self.assertEqual((path / "followup.txt").read_text(), "new work")
        self.commit(path, "followup.txt", "new commit")
        ahead = self.tasks.merge_worktree(OWNER, task)
        self.assertEqual(ahead["cleanup_error"]["code"], "conflict")
        self.assertEqual((path / "followup.txt").read_text(), "new commit")

    async def test_commit_tool_requires_writable_workspaces_and_records_commit(self):
        task, path = self.task("save")
        mcp = create(self.store)
        args = {"task_id": task, "message": "Save draft"}
        (path / "draft.txt").touch()
        for root in (self.repo, path):
            self.store.set_workspace_mode(root, "ro")
            with self.assertRaisesRegex(ToolError, '"code": "workspace_read_only"'):
                await mcp.call_tool("commit_task_worktree", args)
            self.store.set_workspace_mode(root, "rw")
        for message in ("", "   ", "bad\0message"):
            with self.assertRaisesRegex(Fault, "invalid"):
                self.tasks.commit_worktree(OWNER, task, message)
        saved = json.loads((await mcp.call_tool("commit_task_worktree", args))[0].text)
        self.assertEqual(
            saved,
            {
                "committed": True,
                "commit": self.git("rev-parse", "HEAD", cwd=path),
                "dirty_files": 0,
            },
        )
        self.assertEqual(
            self.git("show", "-s", "--format=%an %s", cwd=path), "Test Save draft"
        )
        self.assertEqual(
            self.tasks.commit_worktree(OWNER, task), {**saved, "committed": False}
        )
        with self.store.tx(False) as db:
            events = db.execute(
                "SELECT detail FROM events WHERE task=? AND kind='worktree_committed'",
                (task,),
            )
            self.assertEqual([json.loads(row["detail"]) for row in events], [saved])

    async def test_task_file_tools_and_history_target_the_linked_checkout(self):
        task, path = self.task("files")
        (path / "file.txt").write_text("staged\n")
        self.git("add", "file.txt", cwd=path)
        (path / "file.txt").write_text("unique worktree contents\n")
        self.assertIn(
            "unique worktree", self.files.read(OWNER, task, "file.txt", 1, 1)["text"]
        )
        self.assertEqual(
            self.files.search(OWNER, task, "unique worktree")["entries"][0]["path"],
            "file.txt",
        )
        self.assertEqual(
            self.files.browse(OWNER, task)["entries"][0]["path"], "file.txt"
        )
        diff = self.files.git_diff(OWNER, task, "file.txt")
        self.assertEqual(diff["status"], "MM file.txt")
        self.assertIn("+staged", diff["diff"])
        self.assertIn("+unique worktree contents", diff["diff"])
        self.assertEqual(
            self.files.git_diff(OWNER, task, workspace=str(self.repo))["status"], ""
        )
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            self.tasks.bind(OWNER, task, 0, "main-thread", "wrong", cwd=self.repo)
        self.tasks.bind(OWNER, task, 0, "linked-thread", "bind", cwd=path)
        history = History(self.store)
        with patch.object(
            history,
            "codex_page",
            return_value={
                "cwd": str(path),
                "data": [{"id": "turn", "status": "completed", "items": []}],
            },
        ):
            result = await history.read(OWNER, task, 1, None, True)
        self.assertEqual(result["turns"][0]["turn_id"], "turn")

    async def test_unbound_sandbox_and_desktop_dispatch_use_separate_baselines(self):
        parent = self.tasks.create(OWNER, "parent", "parent")["task_id"]
        options = dict(parent_task_id=parent, session_role="subagent")
        first, sandbox_path = self.task("sandbox", **options)
        second, desktop_path = self.task("desktop", **options)
        sandbox_run = self.dispatch(first)
        desktop_run = self.dispatch(second, "desktop_queue")
        threads = {str(path): str(uuid4()) for path in (sandbox_path, desktop_path)}
        desktop_thread = threads[str(desktop_path)]
        api = SimpleNamespace(
            new=AsyncMock(
                side_effect=lambda *, cwd, model, reasoning_effort: threads[cwd]
            ),
            set_thread_name=AsyncMock(),
            materialize_desktop=AsyncMock(),
            thread=AsyncMock(
                return_value={"cwd": str(desktop_path), "status": {"type": "notLoaded"}}
            ),
            latest_turn=AsyncMock(return_value=""),
            start=AsyncMock(return_value="sandbox-turn"),
            queue_desktop=AsyncMock(return_value={"message_id": "queued"}),
            release=AsyncMock(return_value="unsubscribed"),
        )
        await Worker(self.store).step(api)
        self.assertEqual(
            {call.kwargs["cwd"] for call in api.new.await_args_list}, set(threads)
        )
        for call in api.new.await_args_list:
            self.assertEqual(call.kwargs["model"], "gpt-6.2-sol")
            self.assertEqual(call.kwargs["reasoning_effort"], "high")
        api.materialize_desktop.assert_awaited_once_with(desktop_thread)
        self.assertEqual(api.start.await_args.kwargs["cwd"], str(sandbox_path))
        self.assertEqual(api.queue_desktop.await_args.kwargs["cwd"], str(desktop_path))
        self.assertEqual(api.queue_desktop.await_args.args[0], desktop_thread)
        for task, run, path in (
            (first, sandbox_run, sandbox_path),
            (second, desktop_run, desktop_path),
        ):
            self.assertEqual(self.tasks.get(OWNER, task)["binding_version"], 1)
            self.assert_baseline(run, path)

    async def test_unbound_agy_session_uses_worktree(self):
        task, path = self.task("agy", executor="agy")
        run = self.dispatch(task)
        api = SimpleNamespace(
            check_inputs=Mock(),
            new=AsyncMock(return_value="agy:session"),
            start=AsyncMock(return_value="prompt"),
        )

        @asynccontextmanager
        async def adapter(settings, observe, wake, *, workspace):
            self.assertEqual(workspace, str(path))
            yield api

        worker = Worker(self.store, agy_adapter=adapter)

        def reconcile(*args):
            self.assert_baseline(run, path)
            (path / "output.txt").write_text("from AGY")
            return "completed", {"summary": "output ready"}, {}, None, None, None

        with patch.object(worker, "reconcile_agy", side_effect=reconcile):
            await worker.step(None)
        api.new.assert_awaited_once_with()
        api.start.assert_awaited_once()
        report = self.runs.get(OWNER, run)["report"]
        self.assertEqual(report["produced_files"][0]["path"], "output.txt")

    def assert_baseline(self, run, path):
        with self.store.tx(False) as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
        self.assertEqual(row["workspace_overlap"], 0)
        self.assertEqual(
            json.loads(zlib.decompress(row["workspace_before"]))["workspace"], str(path)
        )

    async def test_mcp_worktree_tools_respect_read_only_mode(self):
        tools = {tool.name: tool for tool in await create(self.store).list_tools()}
        self.assertTrue(tools["get_worktree_status"].annotations.readOnlyHint)
        for name in ("merge_task_worktree", "remove_task_worktree"):
            self.assertTrue(tools[name].annotations.destructiveHint)
        read_only = {
            tool.name for tool in await create(self.store, read_only=True).list_tools()
        }
        self.assertIn("get_worktree_status", read_only)
        self.assertNotIn("commit_task_worktree", read_only)
        self.assertNotIn("merge_task_worktree", read_only)
        self.assertNotIn("remove_task_worktree", read_only)

    async def test_ui_worktree_routes_require_loopback_and_same_origin(self):
        task, path = self.task("from-ui")
        (path / "ui.txt").write_text("via web UI\n")
        app = make_app(create(self.store), self.store.settings, store=self.store)
        origin = "http://127.0.0.1:8376"
        url = "/api/ui/tasks/" + task + "/worktree/"
        for peer, headers in (
            ("203.0.113.7", {"Origin": origin}),
            ("127.0.0.1", {"Origin": "https://example.org"}),
            ("127.0.0.1", {"Origin": origin, "X-Forwarded-For": "203.0.113.7"}),
            ("127.0.0.1", {}),
        ):
            transport = httpx.ASGITransport(app=app, client=(peer, 54321))
            async with httpx.AsyncClient(
                transport=transport, base_url=origin, headers=headers
            ) as client:
                for operation in ("merge", "remove"):
                    response = await client.post(url + operation, json={})
                    self.assertEqual(response.status_code, 403)
        self.assertTrue(path.is_dir())
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 54321))
        async with httpx.AsyncClient(
            transport=transport, base_url=origin, headers={"Origin": origin}
        ) as client:
            listed = (await client.get("/api/ui/tasks")).json()["tasks"]
            self.assertEqual(listed[0]["worktree"]["path"], str(path))
            invalid = await client.post(url + "merge", json={"strategy": "invalid"})
            self.assertEqual(invalid.status_code, 422)
            dirty = await client.post(url + "merge", json={"auto_commit": False})
            self.assertEqual(dirty.status_code, 409)
            merged = await client.post(
                url + "merge", json={"strategy": "squash", "cleanup": False}
            )
            self.assertEqual(merged.status_code, 200, merged.text)
            self.assertEqual(merged.json()["state"], "merged")
            self.assertTrue(merged.json()["auto_committed"])
            removed = await client.post(url + "remove", json={})
            self.assertEqual(removed.status_code, 200, removed.text)
            self.assertEqual(removed.json()["state"], "removed")
        self.assertFalse(path.exists())
