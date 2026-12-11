import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from test_workflow import restore_v11_schema

from bridge.agy_acp import binding_ref
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.projects import Projects
from bridge.runs import Runs
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks


class ProjectGroups(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "workspace"
        workspace.mkdir()
        self.store = Store(
            Settings(workspace, root / "state", memory_server=("fake-memory-server",))
        )
        self.projects = Projects(self.store)
        self.tasks, self.runs = Tasks(self.store), Runs(self.store)
        self.actor = "test:collaborator"

    def project(self, slug="art", **fields):
        return self.projects.create(
            OWNER, {"slug": slug, "name": "项目 " + slug, **fields}
        )

    def task(self, name):
        return self.tasks.create(OWNER, name, f"task-{name}")["task_id"]

    def queue(self, task, key="go", *, binding=0):
        return self.runs.dispatch(OWNER, task, 0, binding, key, "合成计划", 0)["run_id"]

    def add(self, project, kind, target, **fields):
        (link,) = self.projects.add_links(
            OWNER, project, [{"kind": kind, "target_id": target, **fields}]
        )
        return link

    def activate(self, run, state="running"):
        self.runs.claim_all()
        with self.store.tx() as db:
            db.execute("UPDATE runs SET state='running' WHERE id=?", (run,))
            if state != "running":
                db.execute("UPDATE runs SET state=? WHERE id=?", (state, run))

    def test_v8_migration_preserves_bindings_and_active_run_constraints(self):
        task = self.task("existing")
        self.tasks.bind(OWNER, task, 0, "fixture-thread", "bind")
        run = self.queue(task, binding=1)
        self.activate(run)
        with self.store.tx() as db:
            restore_v11_schema(db)
            db.execute("ALTER TABLE tasks DROP COLUMN workspace")
            db.execute("DROP TABLE custom_workspaces")
            db.execute("DROP TABLE project_links")
            db.execute("DROP TABLE projects")
            db.execute("PRAGMA user_version=8")
            before = tuple(
                db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            )

        migrated = Store(self.store.settings)
        groups = Projects(migrated)
        project = groups.create(OWNER, {"slug": "migration", "name": "迁移测试"})
        groups.add_links(OWNER, project["id"], [{"kind": "task", "target_id": task}])
        with migrated.tx(False) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
            self.assertEqual(
                tuple(db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()),
                before,
            )
            self.assertEqual(
                tuple(
                    db.execute("SELECT task,thread,version FROM bindings").fetchone()
                ),
                (task, "fixture-thread", 1),
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        other = self.queue(self.task("other"), "next")
        with self.assertRaises(sqlite3.IntegrityError), migrated.tx() as db:
            db.execute(
                "UPDATE runs SET thread=?,state='dispatching' WHERE id=?",
                ("fixture-thread", other),
            )
        self.assertEqual(self.runs.get(OWNER, other)["state"], "queued")

    async def test_project_and_links_crud_with_tasks_and_handoff(self):
        first = self.project(key_docs=["doc-1", "验收清单"], memory_tag="sample-art")
        self.assertTrue(first["created_at"])
        self.assertTrue(first["updated_at"])
        with self.assertRaisesRegex(Fault, "conflict"):
            self.project()
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.projects.create(self.actor, {"slug": "denied", "name": "denied"})
        task = self.task("渲染")
        run = self.queue(task)
        self.activate(run, "waiting_input")
        task_link = self.add("art", "task", task, sort_order=4)
        codex_link = self.add("art", "codex", "fixture", label="主线程", sort_order=2)
        self.add("art", "agy", "acp-fixture", sort_order=3)
        self.add(
            "art",
            "gemini",
            "",
            label="策划",
            url="https://gemini.google.com/app/fixture",
        )
        with self.assertRaises(ValidationError):
            self.add("art", "gemini", "", url="file:///private/tmp/synthetic")
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.add("art", "task", "missing-task")
        with self.assertRaisesRegex(Fault, "conflict"):
            self.add("art", "codex", "fixture")
        self.assertEqual(
            self.projects.add_links(
                OWNER, "art", [{"kind": "task", "target_id": task}], skip_existing=True
            ),
            [],
        )

        self.projects.update(
            OWNER, "art", {"slug": "visuals", "description": "交付说明"}
        )
        changed = self.projects.update_link(
            OWNER, first["id"], codex_link["id"], {"label": "验收线程", "role": "验收"}
        )
        self.assertEqual((changed["label"], changed["role"]), ("验收线程", "验收"))
        self.assertEqual(
            self.projects.list(OWNER),
            [
                {
                    "id": first["id"],
                    "slug": "visuals",
                    "name": "项目 art",
                    "pinned": False,
                    "link_count": 4,
                    "active_run_count": 1,
                }
            ],
        )
        context = await self.projects.get_context(
            OWNER, "visuals", include_memory=False
        )
        self.assertEqual(context["tasks"][0]["latest_run"]["id"], run)
        self.assertEqual(context["tasks"][0]["phase"], "executing")
        self.assertEqual(context["tasks"][0]["plan_version"], 1)
        self.assertEqual(context["tasks"][0]["latest_run"]["state"], "waiting_input")
        self.assertIn(run, context["recommended_next_step"])
        self.assertEqual(
            [row["kind"] for row in context["links"]], ["gemini", "codex", "agy"]
        )
        self.assertEqual(context["key_docs"], ["doc-1", "验收清单"])
        for prompt in self.projects.prompts(OWNER, first["id"]).values():
            self.assertIn("get_project_context('visuals')", prompt)
            self.assertIn(task, prompt)
            self.assertIn("doc-1", prompt)

        self.projects.delete_link(OWNER, "visuals", task_link["id"])
        self.assertEqual(self.projects.list(OWNER)[0]["active_run_count"], 0)
        self.projects.delete(OWNER, first["id"])
        with self.store.tx(False) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM project_links").fetchone()[0], 0
            )
        self.assertEqual(self.runs.get(OWNER, run)["state"], "waiting_input")

    def test_task_prompts_include_only_target_and_its_children(self):
        project = self.project(name="宝石", key_docs=["会话表"], memory_tag="gem-notes")
        task = self.task("定位任务")
        sibling = self.task("独立并行任务")
        self.projects.add_task(OWNER, project["id"], task)
        self.projects.add_task(OWNER, project["id"], sibling)
        self.tasks.update_session(OWNER, task, session_name="定位宝石会话")
        child = self.tasks.create(
            OWNER, "扫描索引", "child", parent_task_id=task, session_role="subagent"
        )["task_id"]
        other_child = self.tasks.create(
            OWNER,
            "独立子任务",
            "other-child",
            parent_task_id=sibling,
            session_role="subagent",
        )["task_id"]
        self.tasks.bind(OWNER, task, 0, "target-thread", "bind-target")
        self.tasks.bind(OWNER, sibling, 0, "unrelated-thread", "bind-unrelated")
        run = self.queue(task, "target-run", binding=1)
        other_run = self.queue(sibling, "unrelated-run", binding=1)
        self.tasks.set_desktop_queue(task, True)
        tree = self.store.settings.workspace.with_name("定位 worktree")
        with self.store.tx() as db:
            db.execute(
                "UPDATE tasks SET workspace=?,worktree_path=?,worktree_branch=? WHERE id=?",
                (str(self.store.settings.workspace), str(tree), "work/locate", task),
            )
            db.execute(
                "UPDATE runs SET report=? WHERE id=?",
                (json.dumps({"summary": "已核对索引"}), run),
            )
        with patch(
            "bridge.projects.codex_title", return_value="Codex 宝石检索"
        ) as title:
            prompts = self.projects.task_prompts(OWNER, task)
            title.assert_called_once_with("target-thread")

        self.assertEqual(set(prompts), {"gemini_handoff", "executor_handoff"})
        for prompt in prompts.values():
            for value in (
                "项目「宝石」- 任务「定位宝石会话」",
                f"task_id：{task}",
                f"工作区：{self.store.settings.workspace}",
                f"Worktree：{tree}（分支：work/locate）",
                "Codex 宝石检索（codex://threads/target-thread）",
                "最新 Plan：v1",
                f"最近 Run：{run}（queued）",
                "已核对索引",
                "desktop_queue：已开启",
                f"扫描索引（task_id：{child}）",
                "memory_tag：gem-notes",
                "关键文档：会话表",
            ):
                self.assertIn(value, prompt)
            for value in (
                sibling,
                other_child,
                other_run,
                "独立并行任务",
                "独立子任务",
                "unrelated-thread",
                "get_project_context",
            ):
                self.assertNotIn(value, prompt)
        self.assertIn(f"get_task('{task}')", prompts["gemini_handoff"])
        self.assertIn(f"get_run('{run}')", prompts["gemini_handoff"])

    def test_task_prompts_use_the_bound_agy_session_label(self):
        store = Store(
            replace(self.store.settings, agy=("fake-agy", "acp", "--sandbox"))
        )
        tasks = Tasks(store)
        project = self.project(name="宝石")
        task = tasks.create(OWNER, "整理索引", "agy-task", executor="agy")["task_id"]
        tasks.bind(
            OWNER, task, 0, binding_ref("agy-fixture"), "agy-bind", executor="agy"
        )
        self.add(project["id"], "agy", "agy-fixture", label="AGY 索引维护")
        self.projects.add_task(OWNER, project["id"], task)

        for prompt in self.projects.task_prompts(OWNER, task).values():
            self.assertIn("AGY 会话：AGY 索引维护（agy-fixture）", prompt)
            self.assertIn("desktop_queue：已关闭", prompt)
            self.assertNotIn("codex://threads/", prompt)

    async def test_project_links_do_not_grant_task_history_or_memory_access(self):
        project = self.project(key_docs=["owner-doc"])
        task = self.task("private")
        self.tasks.bind(OWNER, task, 0, "private-thread", "bind")
        run = self.queue(task, binding=1)
        self.activate(run)
        self.add(project["id"], "task", task)
        self.add(project["id"], "codex", "private-thread")
        self.add(
            project["id"],
            "gemini",
            "private-gemini",
            url="https://example.test/private",
        )
        self.projects.memory.call = AsyncMock(
            return_value={
                "records": [{"document_id": "background", "summary": "核对原文"}]
            }
        )

        self.assertEqual(self.projects.list(self.actor), [])
        with self.assertRaisesRegex(Fault, "unavailable"):
            await self.projects.get_context(self.actor, "art")
        self.tasks.grant(task, self.actor, ["read"])
        context = await self.projects.get_context(self.actor, "art")
        self.assertIsNone(context["tasks"][0]["latest_run"])
        self.assertEqual(context["links"], [])
        self.assertEqual(context["key_docs"], [])
        self.assertEqual(context["memory_status"], "not_authorized")
        self.projects.memory.call.assert_not_awaited()
        self.assertEqual(self.projects.list(self.actor)[0]["active_run_count"], 0)

        self.tasks.grant(task, self.actor, ["read", "private_history", "memory"])
        context = await self.projects.get_context(self.actor, "art")
        self.assertEqual(context["tasks"][0]["latest_run"]["id"], run)
        self.assertEqual(context["memory_task_id"], task)
        self.assertEqual(context["memory"][0]["document_id"], "background")
        self.projects.memory.call.assert_awaited_once_with(
            self.actor, task, "recall", {"query": "项目 art"}
        )

    async def test_group_context_and_memory_size_limits(self):
        project = self.project(memory_tag="viz-art", key_docs=["文" * 160] * 12)
        for n in range(22):
            self.add("art", "task", self.task("项" * 100 + str(n)))
            self.add(
                "art",
                "gemini",
                f"chat-{n}",
                url="https://example.test/" + "路" * 700 + str(n),
            )
        rows = [{"document_id": "obsolete", "summary": "old", "superseded": True}]
        rows += [
            {
                "document_id": f"doc-{i}",
                "summary": "记" * 500,
                "source": "原" * 100,
                "evidence": "raw-evidence" * 10000,
            }
            for i in range(20)
        ]
        self.projects.memory.call = AsyncMock(return_value={"records": rows})
        context = await self.projects.get_context(
            OWNER, project["id"], True, "纹理", 2000
        )
        self.assertEqual(context["memory_status"], "ok")
        self.assertLessEqual(len(context["tasks"]), 12)
        self.assertLessEqual(len(context["links"]), 18)
        self.assertTrue(all(context["truncated"].values()))
        self.assertLessEqual(len(json.dumps(context, ensure_ascii=False)), 12300)
        self.assertLessEqual(len(context["memory"]), 8)
        self.assertLessEqual(
            len(json.dumps(context["memory"], ensure_ascii=False)), 2400
        )
        self.projects.memory.call.assert_awaited_once_with(
            OWNER, context["memory_task_id"], "recall", {"query": "viz-art 纹理"}
        )

        result = await self.projects.search_memory(OWNER, "art", "预览", 80)
        self.assertGreater(len(result["memory"]), 0)
        self.assertLessEqual(len(result["memory"]), 8)
        self.assertLessEqual(
            len(json.dumps(result["memory"], ensure_ascii=False)), 3600
        )
        for item in result["memory"]:
            self.assertLessEqual(len(item["summary"]), 240)
            self.assertNotEqual(item["document_id"], "obsolete")
            self.assertNotIn("evidence", item)
        small = await self.projects.search_memory(OWNER, "art", "预览", 2)
        self.assertEqual(len(small["memory"]), 2)

    async def test_unconfigured_memory_keeps_project_and_task_recall_available(self):
        self.project()
        task = self.task("Shared task")
        self.add("art", "task", task)
        settings = replace(self.store.settings, memory_server=())
        groups = Projects(Store(settings))
        with patch("bridge.memory.stdio_client") as connect:
            context = await groups.get_context(OWNER, "art")
            recall = await groups.memory.call(OWNER, task, "recall", {"query": "art"})
        self.assertEqual(context["tasks"][0]["task_id"], task)
        self.assertEqual(context["memory"], [])
        self.assertEqual(recall, {"records": []})
        connect.assert_not_called()

    async def test_memory_failure_and_revocation_keep_main_context_available(self):
        self.project()
        task = self.task("共享")
        self.add("art", "task", task)
        self.projects.memory.call = AsyncMock(side_effect=TimeoutError("test"))
        result = await self.projects.get_context(OWNER, "art")
        self.assertEqual(result["memory_status"], "unavailable")
        self.assertEqual(result["memory"], [])
        self.assertEqual(result["tasks"][0]["task_id"], task)
        disabled = await self.projects.get_context(OWNER, "art", False)
        self.assertEqual(disabled["memory_status"], "disabled")
        self.projects.memory.call.assert_awaited_once()

        self.tasks.grant(task, self.actor, ["read", "memory"])

        async def revoke(*_args):
            self.tasks.grant(task, self.actor, ["read"])
            return {"records": [{"document_id": "removed", "summary": "revoked"}]}

        self.projects.memory.call.side_effect = revoke
        result = await self.projects.get_context(self.actor, "art")
        self.assertEqual(result["memory"], [])
        self.assertIsNone(result["memory_task_id"])
        self.assertEqual(result["tasks"][0]["task_id"], task)

    async def test_group_tools_are_available_in_read_only_stdio(self):
        project = self.project()
        mcp = create(self.store, read_only=True)
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        for name in (
            "list_projects",
            "get_project_context",
            "search_project_group_memory",
        ):
            with self.subTest(name=name):
                self.assertIs(tools[name].annotations.readOnlyHint, True)
                self.assertIs(tools[name].annotations.destructiveHint, False)
        self.assertNotIn("create_task", tools)
        response = await mcp.call_tool(
            "get_project_context", {"project": "art", "include_memory": False}
        )
        self.assertEqual(json.loads(response[0].text)["id"], project["id"])

    async def test_local_session_only_project_can_recall_but_cannot_retain_without_a_task(
        self,
    ):
        self.project(memory_tag="fixture-tag")
        self.add("art", "codex", "fixture-thread")
        with self.assertRaisesRegex(Fault, "unavailable"):
            await self.projects.memory.call(OWNER, None, "retain", {})
        self.projects.memory.call = AsyncMock(
            return_value={
                "records": [{"document_id": "handoff-doc", "summary": "下一步核对预览"}]
            }
        )
        result = await self.projects.get_context(OWNER, "art")
        self.assertEqual(result["memory_status"], "ok")
        self.assertEqual(result["memory"][0]["document_id"], "handoff-doc")
        self.projects.memory.call.assert_awaited_once_with(
            OWNER, None, "recall", {"query": "fixture-tag"}
        )
