import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from bridge.config import Settings
from bridge.domain import OWNER, Fault, digest
from bridge.projects import Projects
from bridge.runs import Runs
from bridge.store import Store
from bridge.task_sessions import codex_title, codex_titles
from bridge.tasks import Tasks


class TaskSessions(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        workspace = root / "work"
        workspace.mkdir()
        self.extra = root / "art"
        self.extra.mkdir()
        self.home = root / "codex"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.home)}))
        self.store = Store(Settings(workspace, root / "state"))
        self.store.add_workspace(self.extra)
        self.tasks = Tasks(self.store)
        self.projects = Projects(self.store)

    def test_v15_migration_preserves_36_tasks_and_related_state(self):
        project = self.projects.create(OWNER, {"slug": "legacy", "name": "Legacy"})
        tasks = [
            self.tasks.create(OWNER, f"legacy {i}", str(i), project="legacy")["task_id"]
            for i in range(36)
        ]
        runs = Runs(self.store)
        run = runs.dispatch(OWNER, tasks[0], 0, 0, "dispatch", "legacy plan", 0)[
            "run_id"
        ]
        with self.store.tx() as db:
            db.execute("UPDATE tasks SET phase='complete' WHERE id=?", (tasks[-1],))
            for field in ("pinned", "archived_at", "archived"):
                db.execute(f"ALTER TABLE tasks DROP COLUMN {field}")
            db.execute("ALTER TABLE projects DROP COLUMN pinned")
            db.execute("PRAGMA user_version=15")
            originals = [
                tuple(row) for row in db.execute("SELECT * FROM tasks ORDER BY rowid")
            ]
        for _ in range(2):
            with Store(self.store.settings).tx(False) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
                rows = list(db.execute("SELECT * FROM tasks ORDER BY rowid"))
                self.assertEqual([tuple(row)[:-3] for row in rows], originals)
                self.assertTrue(all(tuple(row)[-3:] == (0, "", 0) for row in rows))
                self.assertEqual(
                    db.execute(
                        "SELECT pinned FROM projects WHERE id=?", (project["id"],)
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    db.execute("SELECT count(*) FROM project_links").fetchone()[0], 36
                )
                self.assertEqual(db.execute("SELECT id FROM runs").fetchone()[0], run)
                self.assertEqual(
                    db.execute("SELECT body FROM plans").fetchone()[0], "legacy plan"
                )

    def test_rollup_pages_cover_every_child_under_either_parent_argument(self):
        parent = self.tasks.create(OWNER, "parent", "parent")["task_id"]
        options = dict(session_role="subagent")
        ids = [
            self.tasks.create(OWNER, str(i), str(i), parent_task=parent, **options)[
                "task_id"
            ]
            for i in range(51)
        ]
        self.assertEqual(
            self.tasks.create(OWNER, "0", "0", parent_task_id=parent, **options)[
                "task_id"
            ],
            ids[0],
        )
        first = self.tasks.collect_subagent_results(OWNER, parent)
        last = self.tasks.collect_subagent_results(OWNER, parent, first["next_offset"])
        self.assertEqual((first["total"], last["total"]), (51, 51))
        self.assertEqual(
            [c["task_id"] for c in first["subagents"] + last["subagents"]], ids
        )
        self.assertNotIn("next_offset", last)
        self.assertEqual(
            self.tasks.collect_subagent_results(OWNER, parent, 100)["subagents"], []
        )

    def test_review_archives_and_rollup_respects_task_and_private_history_grants(self):
        parent = self.tasks.create(OWNER, "parent", "p")["task_id"]
        first, second, hidden = [
            self.tasks.create(
                OWNER, name, name, parent_task_id=parent, session_role="subagent"
            )["task_id"]
            for name in ("first", "second", "hidden")
        ]
        runs = Runs(self.store)
        run = runs.dispatch(OWNER, first, 0, 0, "dispatch", "plan", 0)["run_id"]
        (current,) = runs.claim_all()
        with self.store.tx() as db:
            runs.finish(
                db,
                current,
                "completed",
                {"summary": "text   " * 200, "files": [str(i) for i in range(40)]},
            )
        runs.review(OWNER, run, True, "verified", "accept")
        self.assertTrue(self.tasks.get(OWNER, first)["archived"])
        self.assertEqual(self.tasks.get(OWNER, first)["plan"]["body"], "plan")
        runs.dispatch(OWNER, second, 0, 0, "dispatch2", "plan", 0)
        runs.claim_all()
        self.tasks.grant(parent, "reader", ["read"])
        self.tasks.grant(first, "reader", ["read"])
        self.tasks.grant(second, "reader", ["read"])
        result = self.tasks.collect_subagent_results("reader", parent)
        self.assertEqual(
            (
                result["parent_name"],
                result["total"],
                result["completed"],
                result["running"],
            ),
            ("parent", 2, 1, 1),
        )
        self.assertNotIn(hidden, str(result))
        finished = result["subagents"][0]
        self.assertEqual(
            (
                finished["latest_run_id"],
                finished["latest_run_status"],
                finished["archived"],
            ),
            (run, "completed", True),
        )
        self.assertEqual(len(finished["summary"]), 400)
        self.assertNotIn("  ", finished["summary"])
        self.assertEqual(finished["changed_files"], [str(i) for i in range(20)])
        with self.store.tx() as db:
            db.execute("UPDATE runs SET private=1 WHERE id=?", (run,))
        private = self.tasks.collect_subagent_results("reader", parent)["subagents"][0]
        self.assertEqual(
            (private["latest_run_id"], private["changed_files"], private["summary"]),
            (None, [], ""),
        )
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.tasks.collect_subagent_results("stranger", parent)
        self.assertEqual(self.tasks.collect_subagent_results(OWNER, parent)["total"], 3)

    def test_existing_v12_adds_defaults_without_touching_receipts_or_scheduler(self):
        task = self.tasks.create(OWNER, "旧任务", "old")["task_id"]
        run = Runs(self.store).dispatch(OWNER, task, 0, 0, "go", "plan", 0)["run_id"]
        state = "SELECT id,phase,revision,plan FROM tasks WHERE id=?"
        indexes = "SELECT name,sql FROM sqlite_master WHERE type='index' AND name LIKE 'active_run_%' ORDER BY name"
        with self.store.tx() as db:
            before = tuple(db.execute(state, (task,)).fetchone())
            mutex = [tuple(row) for row in db.execute(indexes)]
            db.execute("PRAGMA user_version=12")
            for field in (
                "parent_task",
                "session_role",
                "session_name",
                "source_chat",
                "worktree_path",
                "worktree_branch",
                "worktree_base",
                "worktree_state",
            ):
                db.execute(f"ALTER TABLE tasks DROP COLUMN {field}")
        migrated = Store(self.store.settings)
        with migrated.tx(False) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
            self.assertEqual(tuple(db.execute(state, (task,)).fetchone()), before)
            self.assertEqual([tuple(row) for row in db.execute(indexes)], mutex)
            self.assertEqual(db.execute("SELECT id FROM runs").fetchone()[0], run)
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
            self.assertEqual(
                tuple(
                    row[field]
                    for field in (
                        "parent_task",
                        "session_role",
                        "session_name",
                        "source_chat",
                    )
                ),
                ("", "main", "", ""),
            )
            self.assertEqual(
                db.execute(
                    "SELECT fingerprint FROM receipts WHERE key='old'"
                ).fetchone()[0],
                digest(["create", "旧任务"]),
            )
        tasks = Tasks(migrated)
        self.assertEqual(
            tasks.create(
                OWNER,
                "旧任务",
                "old",
                session_name="",
                source_chat="",
                session_role="main",
            ),
            {"task_id": task},
        )
        with self.assertRaises(sqlite3.IntegrityError), migrated.tx() as db:
            db.execute("UPDATE tasks SET session_role='other' WHERE id=?", (task,))
        tasks.update_session(OWNER, task, session_name="续作")
        self.assertEqual(
            Tasks(Store(self.store.settings)).get(OWNER, task)["session_name"], "续作"
        )

    def test_v13_migration_preserves_rows_and_legacy_create_receipt(self):
        args = (OWNER, "旧任务", "old")
        legacy = self.tasks.create(*args, session_name="旧会话")
        with self.store.tx() as db:
            db.execute("DROP TABLE thread_archive_leases")
            db.execute("ALTER TABLE tasks DROP COLUMN auto_archive")
            db.execute("PRAGMA user_version=13")
            self.assertEqual(
                db.execute(
                    "SELECT fingerprint FROM receipts WHERE key='old'"
                ).fetchone()[0],
                digest(["create", ["旧任务", {"session_name": "旧会话"}]]),
            )
        migrated = Tasks(Store(self.store.settings))
        self.assertIs(migrated.get(OWNER, legacy["task_id"])["auto_archive"], False)
        self.assertEqual(
            migrated.create(*args, session_name="旧会话", auto_archive=False), legacy
        )
        with self.assertRaisesRegex(Fault, "key_conflict"):
            migrated.create(*args, session_name="旧会话", auto_archive=True)
        one_off = migrated.create(OWNER, "单次", "once", auto_archive=True)
        self.assertEqual(
            migrated.create(OWNER, "单次", "once", auto_archive=True), one_off
        )
        self.assertIs(migrated.find(OWNER, "单次")[0]["auto_archive"], True)
        self.assertIs(migrated.desktop_queue_tasks()[0]["auto_archive"], True)
        with self.assertRaisesRegex(Fault, "key_conflict"):
            migrated.create(OWNER, "单次", "once")

    def test_create_inherits_parent_workspace_and_all_project_memberships(self):
        art = self.projects.create(OWNER, {"slug": "art", "name": "美术"})
        game = self.projects.create(OWNER, {"slug": "game", "name": "棋盘"})
        shared = self.projects.create(OWNER, {"slug": "shared", "name": "共用"})
        parent = self.tasks.create(
            OWNER, "棋盘任务", "parent", workspace=self.extra.name, project=game["slug"]
        )["task_id"]
        self.projects.add_task(OWNER, shared["slug"], parent)

        options = dict(
            parent_task_id=parent,
            session_name="美术主会话",
            source_chat="@宝石原型图",
            project=art["id"],
        )
        child = self.tasks.create(OWNER, "实现原型", "child", **options)["task_id"]
        self.assertEqual(
            self.tasks.create(OWNER, "实现原型", "child", **options), {"task_id": child}
        )
        with self.assertRaisesRegex(Fault, "key_conflict"):
            self.tasks.create(
                OWNER, "实现原型", "child", **{**options, "session_role": "subagent"}
            )
        opened = self.tasks.get(OWNER, child)
        self.assertEqual(opened["workspace"], str(self.extra))
        for field in ("parent_task_id", "session_name", "source_chat"):
            self.assertEqual(opened[field], options[field])
        self.assertEqual(self.tasks.find(OWNER, "美术主会话")[0]["id"], child)
        self.assertEqual(self.tasks.get(OWNER, parent)["children"][0]["task_id"], child)
        memberships = self.projects.task_memberships(OWNER)
        self.assertEqual(
            {item["slug"] for item in memberships[child]}, {"art", "game", "shared"}
        )
        self.assertEqual(
            self.projects.detail(OWNER, "art")["tasks"][0]["parent_task_id"], parent
        )

        with self.assertRaisesRegex(Fault, "unavailable"):
            self.tasks.create(
                OWNER, "校验回滚", "invalid", parent_task_id=parent, project="missing"
            )
        self.assertEqual(self.tasks.find(OWNER, "校验回滚"), [])
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            self.tasks.create(
                OWNER,
                "校验回滚",
                "invalid",
                workspace=str(self.store.settings.workspace),
                parent_task_id=parent,
            )
        matching = self.tasks.create(
            OWNER,
            "校验回滚",
            "invalid",
            workspace=self.extra.name,
            parent_task_id=parent,
        )
        self.assertEqual(
            self.tasks.get(OWNER, matching["task_id"])["workspace"], str(self.extra)
        )

    def test_hierarchy_validates_permissions_and_depth(self):
        a = self.tasks.create(OWNER, "顶层", "a")["task_id"]
        b = self.tasks.create(OWNER, "子会话", "b", parent_task_id=a)["task_id"]
        c = self.tasks.create(OWNER, "独立", "c")["task_id"]
        project, _ = self.projects.create_for_task(OWNER, a)
        self.assertEqual(
            {
                task["task_id"]
                for task in self.projects.detail(OWNER, project["id"])["tasks"]
            },
            {a, b},
        )
        self.tasks.grant(a, "reader", ["read"])
        self.assertEqual(self.tasks.get("reader", a)["children"], [])
        self.tasks.bind(OWNER, b, 0, "private", "bind")
        (self.home / "session_index.jsonl").write_text(
            json.dumps({"id": "private", "thread_name": "私有会话"})
        )
        self.tasks.grant(b, "reader", ["read"])
        self.assertEqual(self.tasks.get("reader", a)["children"][0]["codex_title"], "")
        self.tasks.grant(b, "reader", ["private_history"])
        self.assertEqual(
            self.tasks.get("reader", a)["children"][0]["codex_title"], "私有会话"
        )
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.tasks.update_session("reader", b, session_name="changed")
        for task, parent in ((c, c), (a, c), (c, b)):
            with self.assertRaisesRegex(Fault, "conflict"):
                self.tasks.update_session(OWNER, task, parent_task_id=parent)
        self.tasks.update_session(
            OWNER, b, parent_task_id="", source_chat="", session_role="subagent"
        )
        self.assertEqual(self.tasks.get(OWNER, a)["children"], [])
        self.assertEqual(self.tasks.get(OWNER, b)["session_role"], "subagent")

    def test_codex_titles_take_latest_index_entry_and_use_readonly_sqlite_fallback(
        self,
    ):
        self.assertEqual(codex_title("absent"), "")
        state = self.home / "state_5.sqlite"
        self.assertFalse(state.exists())
        with closing(sqlite3.connect(state)) as db:
            db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY,title TEXT)")
            db.executemany(
                "INSERT INTO threads VALUES(?,?)",
                [("first", "旧标题"), ("fallback", "首行\n次行 " + "字" * 200)],
            )
            db.commit()
        rows = [
            {"id": "first", "thread_name": "旧版"},
            {"id": "first", "thread_name": "新版\nCodex 标题"},
            {"id": "fallback", "thread_name": " "},
            {"id": ["malformed"], "thread_name": "无效"},
        ]
        index = self.home / "session_index.jsonl"
        index.write_text("\n".join(json.dumps(row) for row in rows) + "\n{bad json\n")
        before = state.read_bytes(), index.read_bytes()
        titles = codex_titles(["first", "fallback", "absent"])
        self.assertEqual(titles["first"], "新版 Codex 标题")
        self.assertTrue(titles["fallback"].startswith("首行 次行 "))
        self.assertEqual(len(titles["fallback"]), 160)
        self.assertEqual((state.read_bytes(), index.read_bytes()), before)
        state.write_text("corrupt")
        self.assertEqual(codex_title("fallback"), "")

    def test_dispatch_sets_source_atomically_and_last_update_survives_retries(self):
        task = self.tasks.create(OWNER, "任务", "create")["task_id"]
        runs = Runs(self.store)
        with self.assertRaisesRegex(Fault, "stale_plan"):
            runs.dispatch(OWNER, task, 1, 0, "failed", source_chat="未派发")
        self.assertEqual(self.tasks.get(OWNER, task)["source_chat"], "")
        first = runs.dispatch(
            OWNER, task, 0, 0, "dispatch", "计划", 0, source_chat="@原型"
        )
        self.assertEqual(self.tasks.get(OWNER, task)["source_chat"], "@原型")
        self.tasks.update_session(OWNER, task, source_chat="@修改")
        self.assertEqual(
            runs.dispatch(
                OWNER, task, 0, 0, "dispatch", "计划", 0, source_chat="@原型"
            ),
            first,
        )
        self.assertEqual(self.tasks.get(OWNER, task)["source_chat"], "@修改")
