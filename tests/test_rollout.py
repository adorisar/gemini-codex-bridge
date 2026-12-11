import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from bridge import rollout
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.history import History
from bridge.store import Store
from bridge.tasks import Tasks


def record(kind, **payload):
    return (json.dumps({"type": kind, "payload": payload}) + "\n").encode()


def event(name, turn=None, **payload):
    if turn:
        payload["turn_id"] = turn
    return record("event_msg", type=name, **payload)


def response(role, text):
    return record(
        "response_item",
        type="message",
        role=role,
        content=[
            {"type": "input_text" if role == "user" else "output_text", "text": text}
        ],
    )


def completed(turn, prompt="request", *, pre_start=False):
    start = event("task_started", turn)
    user = response("user", prompt)
    return (
        (user + start if pre_start else start + user)
        + event("user_message", message=prompt)
        + response("assistant", f"finished {turn}")
        + event("task_complete", turn, last_agent_message=f"finished {turn}")
    )


class TailReader(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "rollout.jsonl"

    def test_large_file_reads_one_tail_block_and_paginates_across_append(self):
        with self.path.open("wb") as handle:
            handle.seek(230 * 1024**2)
            handle.write(b"\n")
            for index in range(18):
                handle.write(completed(f"turn-{index}", pre_start=index % 2 == 0))
        bytes_read = []
        original = rollout.open_rollout

        @contextmanager
        def tracked(path):
            with original(path) as handle:
                read = handle.read

                def measure(size):
                    self.assertGreater(size, 0)
                    data = read(size)
                    bytes_read.append(len(data))
                    return data

                with patch.object(handle, "read", side_effect=measure):
                    yield handle

        with patch.object(rollout, "open_rollout", tracked):
            page = rollout.read_tail(self.path, limit=3)
        self.assertEqual(bytes_read, [rollout.BLOCK_BYTES])
        self.assertEqual(
            [t["id"] for t in page["data"]], ["turn-17", "turn-16", "turn-15"]
        )
        with self.path.open("ab") as handle:
            handle.write(completed("newest"))
        page = rollout.read_tail(self.path, limit=2, cursor=page["nextCursor"])
        self.assertEqual([t["id"] for t in page["data"]], ["turn-14", "turn-13"])

    def test_exact_turn_and_marker_with_anchor_after_large_record(self):
        self.path.write_bytes(
            completed("older", "[bridge-run stale]\nrequest")
            + event("task_started", "target")
            + response("user", "[bridge-run wanted]\nrequest")
            + record("response_item", type="function_call_output", output="A" * 900_000)
            + event(
                "item_completed",
                "target",
                item={
                    "type": "FileChange",
                    "changes": [{"path": "output.txt", "kind": {"type": "add"}}],
                },
            )
            + event("task_complete", "target", last_agent_message="saved")
            + event("task_started", "aborted")
            + response("user", "[bridge-run another]\nrequest")
            + event("turn_aborted", "aborted")
            + b'{"incomplete":'
        )
        result = rollout.read_tail(self.path, run="wanted", after_turn="older", limit=2)
        self.assertTrue(result["anchor"])
        (target,) = result["data"]
        self.assertEqual((target["id"], target["status"]), ("target", "completed"))
        self.assertEqual(target["items"][-1]["text"], "saved")
        self.assertIn("output.txt", repr(target["items"]))
        self.assertNotIn("A" * 64, repr(target))
        self.assertTrue(result["truncated"])
        (target,) = rollout.read_tail(self.path, turn_id="aborted")["data"]
        self.assertEqual(target["status"], "interrupted")
        self.assertFalse(
            rollout.read_tail(self.path, run="stale", after_turn="older")["data"]
        )

    def test_missing_target_has_a_hard_read_budget(self):
        with self.path.open("wb") as handle:
            handle.seek(230 * 1024**2)
            handle.write(b"\n")
            handle.write(completed("newest"))
        with patch.object(rollout, "TAIL_BYTES", 1024 * 1024):
            result = rollout.read_tail(self.path, turn_id="outside-budget")
        self.assertEqual(result["data"], [])
        self.assertTrue(result["truncated"])
        self.assertLessEqual(
            self.path.stat().st_size - result["nextCursor"][2], 1024**2
        )

    def test_rolled_back_turn_is_hidden(self):
        self.path.write_bytes(
            completed("kept")
            + completed("discarded")
            + event("thread_rolled_back", num_turns=1)
            + completed("new")
        )
        result = rollout.read_tail(self.path, limit=1)
        self.assertEqual(result["data"][0]["id"], "new")
        result = rollout.read_tail(self.path, cursor=result["nextCursor"], limit=3)
        self.assertEqual([t["id"] for t in result["data"]], ["kept"])


class LocalHistory(unittest.IsolatedAsyncioTestCase):
    async def test_extra_workspace_rollout_uses_session_metadata_for_file_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            main, extra = root / "main", root / "miniapp-map"
            main.mkdir()
            cwd = extra / "packages"
            cwd.mkdir(parents=True)
            home = root / "codex"
            sessions = home / "archived_sessions"
            sessions.mkdir(parents=True)
            thread = str(uuid4())
            path = sessions / f"rollout-2026-12-03T00-00-00-{thread}.jsonl"
            path.write_bytes(
                record("session_meta", id=thread, cwd=str(cwd))
                + event("task_started", "turn")
                + event(
                    "item_completed",
                    "turn",
                    item={
                        "type": "FileChange",
                        "changes": [
                            {"path": str(extra / "root.txt"), "kind": {"type": "add"}},
                            {"path": "child.txt", "kind": {"type": "add"}},
                            {"path": str(main / "other.txt"), "kind": {"type": "add"}},
                        ],
                    },
                )
                + event("task_complete", "turn", last_agent_message="saved")
            )
            settings = Settings(main, root / "state", extra_workspaces=(extra,))
            store = Store(settings)
            tasks = Tasks(store)
            task = tasks.create(OWNER, "extra", "create")["task_id"]
            tasks.bind(OWNER, task, 0, thread, "bind")
            with (
                patch.dict(os.environ, {"CODEX_HOME": str(home)}),
                patch("bridge.codex.unix_connect", AsyncMock()) as connect,
            ):
                self.assertEqual(tasks.get(OWNER, task)["workspace"], str(extra))
                self.assertEqual(tasks.find(OWNER, "extra")[0]["workspace"], str(extra))
                with store.tx(False) as db:
                    self.assertEqual(store.task(db, OWNER, task)["workspace"], "")
                result = await History(store).read(OWNER, task, 1, None, True)
                self.assertEqual(
                    result["turns"][0]["report"]["files"],
                    ["root.txt", "packages/child.txt"],
                )
                unregistered = Store(Settings(main, settings.state))
                self.assertEqual(
                    Tasks(unregistered).get(OWNER, task)["workspace"], str(main)
                )
                with self.assertRaisesRegex(Fault, "workspace_mismatch"):
                    await History(unregistered).read(OWNER, task, 1, None, True)
                connect.assert_not_awaited()

    async def test_indexed_rollout_history_uses_no_rpc_and_preserves_workspace_check(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "work"
            workspace.mkdir()
            path = root / "fixture.jsonl"
            path.write_bytes(completed("old") + completed("new"))
            store = Store(Settings(workspace, root / "state"))
            tasks = Tasks(store)
            task = tasks.create(OWNER, "test", "create")["task_id"]
            tasks.bind(OWNER, task, 0, "fixture", "bind")
            history = History(store)
            index_path = root / "state_5.sqlite"
            with closing(sqlite3.connect(index_path, isolation_level=None)) as db:
                db.execute("CREATE TABLE threads(id, cwd, rollout_path)")
                db.execute(
                    "INSERT INTO threads VALUES (?, ?, ?)",
                    ("fixture", str(store.settings.workspace / "nested"), str(path)),
                )
            with (
                patch.dict(os.environ, {"CODEX_HOME": str(root)}),
                patch("bridge.codex.unix_connect", AsyncMock()) as connect,
            ):
                result = await history.read(OWNER, task, 1, None, True, page_size=1)
                self.assertEqual(result["turns"][0]["turn_id"], "new")
                older = await history.read(OWNER, task, 1, result["next_cursor"], True)
                self.assertEqual(older["turns"][0]["turn_id"], "old")
                exact = await history.read(OWNER, task, 1, None, True, turn_id="old")
                self.assertEqual(exact["turns"][0]["turn_id"], "old")
                self.assertIsNone(exact["next_cursor"])
                with closing(sqlite3.connect(index_path, isolation_level=None)) as db:
                    db.execute("UPDATE threads SET cwd=?", (str(root / "foreign"),))
                with self.assertRaisesRegex(Fault, "workspace_mismatch"):
                    await history.read(OWNER, task, 1, None, True)
                connect.assert_not_awaited()

    async def test_session_directory_uses_exact_metadata_id(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            thread = str(uuid4())
            sessions = home / "sessions/2026/12/03"
            sessions.mkdir(parents=True)
            path = sessions / f"rollout-2026-12-03T00-00-00-{thread}.jsonl"
            with patch.dict(os.environ, {"CODEX_HOME": str(home)}):
                path.write_bytes(record("session_meta", id=str(uuid4()), cwd=str(home)))
                self.assertIsNone(rollout.find_rollout(thread, self.fail))
                path.write_bytes(record("session_meta", id=thread, cwd=str(home)))
                self.assertEqual(rollout.find_rollout(thread, lambda _: None), path)
