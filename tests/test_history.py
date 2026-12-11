import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from bridge.codex import Codex
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.history import History
from bridge.runs import Runs
from bridge.store import Store
from bridge.tasks import Tasks


class ThreadDiscovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.workspace = root / "work"
        self.workspace.mkdir()
        self.settings = Settings(
            self.workspace,
            root / "state",
            oauth={"mode": "local", "issuer": "https://example.org"},
        )
        self.store = Store(self.settings)
        self.tasks = Tasks(self.store)
        self.task = self.tasks.create(OWNER, "project", "new")["task_id"]
        self.tasks.bind(OWNER, self.task, 0, "thread-bound", "bind")
        self.history = History(self.store)

    async def test_discovery_is_owner_only_and_reports_current_binding(self):
        web_owner = self.settings.web_owner
        self.tasks.grant(self.task, "collaborator", ["read", "private_history"])
        with patch("bridge.history.Codex") as adapter:
            backend = adapter.return_value.__aenter__.return_value
            backend.recent_threads = AsyncMock(
                return_value=[
                    {
                        "id": "thread-bound",
                        "cwd": str(self.settings.workspace),
                        "name": " Saved  title ",
                        "preview": "private preview",
                        "updatedAt": 20,
                    },
                    {
                        "id": "thread-unbound",
                        "cwd": str(self.settings.workspace),
                        "preview": "First\nmessage",
                        "updatedAt": 10,
                    },
                    {"id": "elsewhere", "cwd": "/somewhere-else"},
                ]
            )
            with self.assertRaises(Fault):
                await self.history.list_threads("collaborator", 20)
            adapter.assert_not_called()
            metadata = (await self.history.list_threads(web_owner, 20))["threads"]
            self.assertEqual(
                metadata,
                [
                    {
                        "thread_id": "thread-bound",
                        "title": "Saved title",
                        "updated_at": 20,
                        "bound": True,
                        "workspace": str(self.settings.workspace),
                    },
                    {
                        "thread_id": "thread-unbound",
                        "title": "First message",
                        "updated_at": 10,
                        "bound": False,
                        "workspace": str(self.settings.workspace),
                    },
                ],
            )
            self.tasks.grant(self.task, web_owner, ["read"])
            entry = (await self.history.list_threads(web_owner, 20))["threads"][0]
            self.assertEqual(entry["task_id"], self.task)
            self.tasks.bind(OWNER, self.task, 1, "thread-unbound", "change")
            self.assertFalse(
                (await self.history.list_threads(OWNER, 20))["threads"][0]["bound"]
            )
            backend.recent_threads.assert_awaited_with(20)

    async def test_executor_uses_indexed_workspace_thread_listing(self):
        executor = Codex(self.settings)
        executor.call = AsyncMock(return_value={"data": []})
        self.assertEqual(await executor.recent_threads(3), [])
        executor.call.assert_awaited_once_with(
            "thread/list",
            {
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "useStateDbOnly": True,
                "limit": 100,
            },
        )

    async def test_index_paginates_past_foreign_cwds_and_binds_extra_thread(self):
        extra = self.settings.workspace.with_name("miniapp-map")
        cwd = extra / "packages"
        cwd.mkdir(parents=True)
        store = Store(replace(self.settings, extra_workspaces=(extra,)))
        settings = store.settings
        adapter = Codex(settings)
        modern = {"id": "extra", "cwd": str(cwd), "name": "Extra", "updatedAt": 21}
        foreign = {"id": "foreign", "cwd": str(extra.with_name("miniapp-map-other"))}
        adapter.call = AsyncMock(
            side_effect=[
                {"data": [foreign], "nextCursor": "next"},
                {
                    "data": [
                        modern,
                        {"id": "thread-bound", "cwd": str(settings.workspace)},
                    ]
                },
                {"thread": foreign},
                {"thread": modern},
                {"thread": modern},
                {
                    "data": [
                        {
                            "id": "turn",
                            "status": "completed",
                            "items": [
                                {
                                    "type": "fileChange",
                                    "changes": [
                                        {"path": str(extra / "one.txt")},
                                        {"path": "two.txt"},
                                        {
                                            "path": str(
                                                settings.workspace / "foreign.txt"
                                            )
                                        },
                                    ],
                                }
                            ],
                        }
                    ]
                },
            ]
        )
        tasks = Tasks(store)
        task = tasks.create(OWNER, "extra", "create-extra")["task_id"]
        with (
            patch.object(Codex, "__aenter__", return_value=adapter),
            patch.object(Codex, "__aexit__", return_value=None),
            patch("bridge.rollout.find_rollout", return_value=None),
        ):
            history = History(store)
            entries = (await history.list_threads(OWNER, 2))["threads"]
            self.assertEqual(
                [(item["thread_id"], item["workspace"]) for item in entries],
                [("extra", str(extra)), ("thread-bound", str(settings.workspace))],
            )
            params = {
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "useStateDbOnly": True,
                "limit": 100,
            }
            self.assertEqual(
                adapter.call.await_args_list[:2],
                [
                    call("thread/list", params),
                    call("thread/list", {**params, "cursor": "next"}),
                ],
            )
            with self.assertRaisesRegex(Fault, "workspace_mismatch"):
                await tasks.bind_codex(OWNER, task, 0, "foreign", "outside")
            self.assertEqual(
                await tasks.bind_codex(OWNER, task, 0, "extra", "bind-extra"),
                {"binding_version": 1},
            )
            result = await history.read(OWNER, "codex://threads/extra", 1, None, True)
            self.assertEqual(
                result["turns"][0]["report"]["files"], ["one.txt", "packages/two.txt"]
            )

    async def test_thread_workspace_checks_are_lexical(self):
        executor = Codex(self.settings)
        thread = {"id": "test-thread", "cwd": str(self.settings.workspace)}
        executor.call = AsyncMock(return_value={"thread": thread})
        with patch.object(
            Path, "resolve", side_effect=AssertionError("thread CWD probed")
        ):
            self.assertEqual(await executor.thread(thread["id"]), thread)
            self.assertEqual(await executor.new(), thread["id"])
            for allowed in (
                str(self.settings.workspace / "subproject"),
                str(self.settings.workspace / "nested" / "pkg"),
                f"{self.settings.workspace}/subproject/",
            ):
                thread["cwd"] = allowed
                self.assertEqual(await executor.thread(thread["id"]), thread)
            for rejected in (
                "/test-user/Library/Mobile Documents/foreign-workspace",
                f"{self.settings.workspace}-sibling",
                str(self.settings.workspace.parent),
                f"{self.settings.workspace}/../other",
                "subproject",
                "",
                None,
                f"{self.settings.workspace}/bad\x00dir",
            ):
                thread["cwd"] = rejected
                with self.assertRaisesRegex(Fault, "workspace_mismatch"):
                    await executor.thread(thread["id"])
            thread["cwd"] = "/test-user/Library/Mobile Documents/foreign-workspace"
            with self.assertRaisesRegex(Fault, "workspace_mismatch"):
                await executor.new()

    async def test_summary_combines_change_paths_without_command_arguments(self):
        runs = Runs(self.store)
        run = runs.dispatch(OWNER, self.task, 0, 1, "run", "sample plan", 0)["run_id"]
        with self.store.tx() as db:
            db.execute(
                "UPDATE runs SET turn='done',state='dispatching' WHERE id=?", (run,)
            )
            row = db.execute("SELECT * FROM runs WHERE id=?", (run,)).fetchone()
            runs.finish(
                db, row, "completed", {"produced_files": [{"path": "render.png"}]}
            )
        page = {
            "data": [
                {
                    "id": "done",
                    "status": "completed",
                    "items": [
                        {"type": "agentMessage", "text": "rendered preview"},
                        {
                            "type": "commandExecution",
                            "command": "command --secret dummy",
                            "exitCode": 0,
                        },
                        {
                            "type": "fileChange",
                            "changes": [
                                {"path": str(self.settings.workspace / "source.ts")},
                                {"path": "../private.txt"},
                                {"path": ".env.local"},
                            ],
                        },
                    ],
                },
            ]
        }
        with patch("bridge.history.Codex") as adapter:
            backend = adapter.return_value.__aenter__.return_value
            backend.thread.return_value = {"cwd": str(self.settings.workspace)}
            backend.page = AsyncMock(return_value=page)
            for view in ("summary", "messages"):
                result = (
                    await self.history.read(
                        OWNER,
                        self.task,
                        1,
                        None,
                        False,
                        view,
                    )
                )["turns"][0]["report"]
                self.assertEqual(result["files"], ["source.ts", "render.png"])
                self.assertNotIn("dummy", repr(result))
