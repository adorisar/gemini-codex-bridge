import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from unittest.mock import AsyncMock, patch

from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from bridge import rollout
from bridge.codex import Codex, CodexDisconnected
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.history import History
from bridge.runs import Runs
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.worker import Worker

THREAD = "fixture-thread"
TURN = "fixture-target"


def turn(ident, status="completed", items=()):
    return {"id": ident, "status": status, "items": list(items)}


class HistorySocket:
    def __init__(self, workspace, turns):
        self.workspace = workspace
        self.turns = turns
        self.close_code = None
        self.incoming = asyncio.Queue()
        self.pages = []
        self.requests = []
        self.fail_page = False
        self.resume_error = None
        self.invalid_json = False
        self.live = "notLoaded"
        self.release_status = "unsubscribed"

    async def send(self, raw):
        request = json.loads(raw)
        if "id" not in request:
            return
        self.requests.append(request)
        result = {}
        if request["method"] == "thread/turns/list":
            params = request["params"]
            self.pages.append(params)
            limit, view = params["limit"], params["itemsView"]
            if self.fail_page or (limit > 1 and view == "full"):
                self.incoming.put_nowait(
                    ConnectionClosedError(None, Close(1009, "message too big"))
                )
                return
            start = int((params["cursor"] or "page:0").removeprefix("page:"))
            turns = (
                self.turns[params["threadId"]]
                if isinstance(self.turns, dict)
                else self.turns
            )
            batch = turns[start : start + limit]
            result = {
                "data": batch
                if view == "full"
                else [
                    {"id": value["id"], "status": value["status"]} for value in batch
                ],
                "nextCursor": (
                    f"page:{start + len(batch)}"
                    if start + len(batch) < len(turns)
                    else None
                ),
            }
        if request["method"] == "thread/read":
            result = {
                "thread": {
                    "id": request["params"]["threadId"],
                    "cwd": str(self.workspace),
                    "status": {"type": self.live},
                }
            }
            if self.invalid_json:
                self.incoming.put_nowait('{"private-fixture-value":')
                return
        if request["method"] == "thread/list":
            result = {"data": [{"id": THREAD, "cwd": str(self.workspace)}]}
        if request["method"] == "thread/resume" and self.resume_error:
            self.incoming.put_nowait(
                json.dumps({"id": request["id"], "error": self.resume_error})
            )
            return
        if request["method"] == "thread/unsubscribe":
            result = {"status": self.release_status}
        self.incoming.put_nowait(json.dumps({"id": request["id"], "result": result}))

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if isinstance(message, Exception):
            raise message
        return message

    async def close(self):
        pass


class CodexTracking(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "work"
        workspace.mkdir()
        self.settings = Settings(workspace, root / "state")
        self.store = Store(self.settings)
        self.tasks = Tasks(self.store)
        self.runs = Runs(self.store)
        self.worker = Worker(self.store)

    def queue(self, name):
        task = self.tasks.create(OWNER, name, f"create-{name}")["task_id"]
        return self.runs.dispatch(OWNER, task, 0, 0, f"run-{name}", "fixture", 0)[
            "run_id"
        ]

    def running(self, name="first", thread=THREAD, turn_id=TURN):
        run = self.queue(name)
        self.runs.claim_all()
        with self.store.tx() as db:
            db.execute("UPDATE runs SET thread=? WHERE id=?", (thread, run))
        self.worker.update(run, state="running", intent="accepted", turn=turn_id)
        return run

    @asynccontextmanager
    async def connect(self, socket):
        with patch(
            "bridge.codex.unix_connect", AsyncMock(return_value=socket)
        ) as connect:
            async with Codex(self.settings, self.worker.observe) as api:
                self.assertEqual(connect.await_args.kwargs["max_size"], 128 * 1024**2)
                yield api

    async def test_active_writer_rpc_reports_thread_locked_without_starting_turn(self):
        socket = HistorySocket(self.settings.workspace, [])
        socket.resume_error = {
            "code": -32600,
            "message": f"thread {THREAD} already has an active writer",
        }
        task = self.tasks.create(OWNER, "locked", "create-locked")["task_id"]
        self.tasks.bind(OWNER, task, 0, THREAD, "bind")
        run = self.runs.dispatch(OWNER, task, 0, 1, "go", "fixture", 0)["run_id"]

        async with self.connect(socket) as api:
            await self.worker.step(api)

        result = self.runs.get(OWNER, run, 0)
        self.assertEqual(
            (result["state"], result["error"]), ("failed", "thread_locked")
        )
        self.assertEqual(
            result["action"],
            "目标线程正被 Codex Desktop 占用，请改用 delivery_mode='desktop_queue' 或在桌面端释放该线程后再派发",
        )
        self.assertEqual(result["failure"]["source"], "codex")
        self.assertEqual(result["failure"]["next_action"], result["action"])
        self.assertNotIn("turn/start", [item["method"] for item in socket.requests])
        (error,) = [event for event in result["events"] if event["kind"] == "rpc_error"]
        self.assertEqual(
            json.loads(error["detail"]),
            {
                "rpc_method": "thread/resume",
                "exception_type": "RpcError",
                "rpc_code": -32600,
            },
        )

    async def test_known_in_progress_uses_metadata_only(self):
        socket = HistorySocket(
            self.settings.workspace, [turn("newer"), turn(TURN, "inProgress")]
        )
        async with self.connect(socket) as api:
            result = await api.locate(THREAD, "run-unused", TURN)
        self.assertEqual(result, {"id": TURN, "status": "inProgress"})
        self.assertEqual([p["itemsView"] for p in socket.pages], ["notLoaded"])

    async def test_history_discovery_and_locate_only_use_read_rpcs(self):
        task = self.tasks.create(OWNER, "bound", "create")["task_id"]
        self.tasks.bind(OWNER, task, 0, THREAD, "bind")
        socket = HistorySocket(self.settings.workspace, [turn(TURN)])
        history = History(self.store)
        with patch("bridge.codex.unix_connect", AsyncMock(return_value=socket)):
            history_page = await history.read(OWNER, task, 1, None, True, page_size=1)
            listed = await history.list_threads(OWNER, 1)
            self.assertEqual(history_page["turns"][0]["turn_id"], TURN)
            self.assertEqual(listed["threads"][0]["thread_id"], THREAD)
            async with Codex(self.settings) as api:
                self.assertEqual((await api.locate(THREAD, "run", TURN))["id"], TURN)
        self.assertEqual(
            {request["method"] for request in socket.requests},
            {"initialize", "thread/read", "thread/list", "thread/turns/list"},
        )
        self.assertEqual(socket.live, "notLoaded")

    async def test_unsubscribe_rpc_for_already_unloaded_thread(self):
        socket = HistorySocket(self.settings.workspace, [turn(TURN)])
        socket.release_status = "notLoaded"
        async with self.connect(socket) as api:
            self.assertEqual(await api.release(THREAD), "notLoaded")
        self.assertEqual(socket.requests[-1]["method"], "thread/unsubscribe")
        self.assertEqual(socket.requests[-1]["params"], {"threadId": THREAD})

    async def test_oversized_disconnect_recovers_exact_terminal_turn_and_unlocks(self):
        run = self.running()
        queued = self.queue("second")
        with self.store.tx() as db:
            db.execute("UPDATE runs SET thread=? WHERE id=?", (THREAD, queued))
        socket = HistorySocket(self.settings.workspace, [])
        socket.fail_page = True
        with self.assertLogs("bridge.codex", "WARNING") as logs:
            async with self.connect(socket) as api:
                await self.worker.step(api)
        self.assertIn("close_code=1009", logs.output[0])
        pending = self.runs.get(OWNER, run)
        self.assertEqual(
            (pending["state"], pending["error"]), ("uncertain", "unknown_effect")
        )
        diagnostic = next(e for e in pending["events"] if e["kind"] == "rpc_error")
        self.assertEqual(
            json.loads(diagnostic["detail"]),
            {
                "rpc_method": "thread/turns/list",
                "exception_type": "CodexDisconnected",
                "close_code": 1009,
                "transport_error": "ConnectionClosedError",
            },
        )
        self.assertEqual([r["id"] for r in self.runs.claim_all()], [run])

        socket = HistorySocket(
            self.settings.workspace,
            [turn(f"other-{i}") for i in range(15)]
            + [turn(TURN, items=[{"type": "agentMessage", "text": "exact turn"}])],
        )
        socket.release_status = "notSubscribed"
        with self.assertLogs("bridge.worker", "WARNING") as logs:
            async with self.connect(socket) as api:
                self.assertEqual(
                    (await api.thread(THREAD))["status"]["type"], "notLoaded"
                )
                await self.worker.step(api)
        self.assertIn("status=notSubscribed", logs.output[0])
        actual = self.runs.get(OWNER, run)
        self.assertEqual((actual["state"], actual["error"]), ("completed", None))
        self.assertEqual(actual["report"]["summary"], "exact turn")
        self.assertEqual(
            [(p["cursor"], p["limit"], p["itemsView"]) for p in socket.pages],
            [
                (None, 12, "notLoaded"),
                ("page:12", 12, "notLoaded"),
                ("page:12", 3, "notLoaded"),
                ("page:15", 1, "full"),
            ],
        )
        self.assertEqual([r["id"] for r in self.runs.claim_all()], [queued])

    async def test_worker_reconnects_and_settles_each_active_codex_thread(self):
        other_thread, other_turn = "other-thread", "other-turn"
        first, second = self.running(), self.running("second", other_thread, other_turn)
        initial = HistorySocket(
            self.settings.workspace,
            {
                THREAD: [turn(TURN, "inProgress")],
                other_thread: [turn(other_turn, "inProgress")],
            },
        )
        initial.live = "active"
        reconnected = HistorySocket(
            self.settings.workspace,
            {
                thread: [
                    turn(turn_id, items=[{"type": "agentMessage", "text": summary}])
                ]
                for thread, turn_id, summary in (
                    (THREAD, TURN, "first result"),
                    (other_thread, other_turn, "second result"),
                )
            },
        )
        connect = AsyncMock(side_effect=[initial, reconnected])
        with (
            patch("bridge.codex.unix_connect", connect),
            patch("bridge.worker.RECONCILE_INTERVAL", 0.02),
            patch("bridge.worker.CODEX_RECONNECT_INTERVAL", 0.02),
            self.assertLogs("bridge.codex", "WARNING"),
        ):
            job = asyncio.create_task(self.worker.run())
            try:
                async with asyncio.timeout(4):
                    while {p["threadId"] for p in initial.pages} != {
                        THREAD,
                        other_thread,
                    }:
                        await asyncio.sleep(0.01)
                    initial.incoming.put_nowait(
                        ConnectionClosedError(None, Close(1009, "fixture disconnect"))
                    )
                    while (
                        sum(
                            r["method"] == "thread/unsubscribe"
                            for r in reconnected.requests
                        )
                        < 2
                    ):
                        await asyncio.sleep(0.01)
            finally:
                job.cancel()
                with suppress(asyncio.CancelledError):
                    await job

        self.assertEqual(connect.await_count, 2)
        self.assertCountEqual(
            [
                r["params"]["threadId"]
                for r in reconnected.requests
                if r["method"] == "thread/unsubscribe"
            ],
            [THREAD, other_thread],
        )
        for run, summary in ((first, "first result"), (second, "second result")):
            result = self.runs.get(OWNER, run)
            self.assertEqual(
                (result["state"], result["report"]["summary"]), ("completed", summary)
            )
        self.assertFalse(
            {"turn/start", "thread/resume"}
            & {r["method"] for r in initial.requests + reconnected.requests}
        )

    async def test_unacknowledged_run_uses_one_turn_pages_and_requires_unique_match(
        self,
    ):
        marker = {"type": "userMessage", "clientId": "owned-run"}
        matching = turn(TURN, items=[marker])
        socket = HistorySocket(self.settings.workspace, [turn("other"), matching])
        async with self.connect(socket) as api:
            self.assertEqual(await api.locate(THREAD, "owned-run", None), matching)
            socket.turns.append(turn("duplicate", items=[marker]))
            with self.assertRaisesRegex(Fault, "ambiguous"):
                await api.locate(THREAD, "owned-run", None)
        self.assertTrue(
            all(p["limit"] == 1 and p["itemsView"] == "full" for p in socket.pages)
        )

    async def test_worker_recovers_from_1009_with_rollout_available_after_close(self):
        run = self.running()
        socket = HistorySocket(self.settings.workspace, [turn(TURN)])
        original = socket.send
        path = self.settings.state / "rollout.jsonl"

        async def send(raw):
            params = json.loads(raw).get("params", {})
            if params.get("itemsView") == "full":
                path.write_text(
                    "".join(
                        json.dumps({"type": "event_msg", "payload": payload}) + "\n"
                        for payload in (
                            {"type": "task_started", "turn_id": TURN},
                            {
                                "type": "task_complete",
                                "turn_id": TURN,
                                "last_agent_message": "local result",
                            },
                        )
                    )
                )
                socket.fail_page = True
            await original(raw)

        socket.send = send
        with (
            patch.object(
                rollout,
                "find_rollout",
                side_effect=lambda *_: path if path.exists() else None,
            ),
            self.assertLogs("bridge.codex", "WARNING") as logs,
        ):
            async with self.connect(socket) as api:
                await self.worker.step(api)
        self.assertIn("close_code=1009", logs.output[0])
        actual = self.runs.get(OWNER, run)
        self.assertEqual(
            (actual["state"], actual["report"]["summary"]),
            ("completed", "local result"),
        )
        self.assertEqual([p["itemsView"] for p in socket.pages], ["notLoaded", "full"])
        self.assertNotIn(
            "thread/unsubscribe", [request["method"] for request in socket.requests]
        )

    async def test_oversized_full_page_is_not_repeated_on_reconnect(self):
        run = self.running()
        socket = HistorySocket(self.settings.workspace, [turn(TURN)])
        original = socket.send

        async def send(raw):
            if json.loads(raw).get("params", {}).get("itemsView") == "full":
                socket.fail_page = True
            await original(raw)

        socket.send = send
        with self.assertLogs("bridge.codex", "WARNING"):
            async with self.connect(socket) as api:
                await self.worker.step(api)
        self.assertEqual(self.runs.get(OWNER, run)["state"], "uncertain")

        reconnected = HistorySocket(self.settings.workspace, [turn(TURN)])
        async with self.connect(reconnected) as api:
            for _ in range(3):
                await self.worker.step(api)
            self.assertFalse(api.reader.done())
        self.assertEqual(
            [page["itemsView"] for page in reconnected.pages], ["notLoaded"] * 3
        )
        self.assertEqual(self.runs.get(OWNER, run)["state"], "uncertain")

    async def test_reader_logs_parse_failure_without_recording_payload(self):
        socket = HistorySocket(self.settings.workspace, [])
        socket.invalid_json = True
        with self.assertLogs("bridge.codex", "WARNING") as logs:
            async with self.connect(socket) as api:
                with self.assertRaises(CodexDisconnected) as lost:
                    await api.thread(THREAD)
        self.assertEqual(lost.exception.transport_error, "JSONDecodeError")
        self.assertEqual(lost.exception.rpc_method, "thread/read")
        self.assertIn("json_offset=", logs.output[0])
        self.assertNotIn("private-fixture-value", logs.output[0])

    async def test_turn_completed_notification_wakes_reconciliation(self):
        run = self.running()
        socket = HistorySocket(self.settings.workspace, [turn(TURN, "inProgress")])
        socket.live = "active"
        first_poll, settled = asyncio.Event(), asyncio.Event()
        original = self.worker.run_step

        async def check(api, row):
            await original(api, row)
            first_poll.set()
            if self.runs.get(OWNER, run)["state"] == "completed":
                settled.set()

        with (
            patch.object(self.worker, "run_step", side_effect=check),
            patch("bridge.codex.unix_connect", AsyncMock(return_value=socket)),
            patch("bridge.worker.RECONCILE_INTERVAL", 60),
        ):
            runner = asyncio.create_task(self.worker.run())
            try:
                await asyncio.wait_for(first_poll.wait(), 2)
                socket.turns[0]["status"] = "completed"
                socket.incoming.put_nowait(
                    json.dumps(
                        {
                            "method": "turn/completed",
                            "params": {
                                "threadId": THREAD,
                                "turn": {"id": TURN, "status": "completed"},
                            },
                        }
                    )
                )
                await asyncio.wait_for(settled.wait(), 2)
            finally:
                runner.cancel()
                with suppress(asyncio.CancelledError):
                    await runner
