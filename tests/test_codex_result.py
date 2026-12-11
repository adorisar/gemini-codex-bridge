"""Exercise the installed Codex binary with isolated, offline test providers."""

import asyncio
import base64
import fcntl
import io
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image

from bridge.codex import Codex
from bridge.config import Settings
from bridge.domain import OWNER
from bridge.runs import Runs
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.worker import Worker


def writer_is_locked(codex_state, thread):
    lock = codex_state / "thread-writer-locks" / f"{thread}.lock"
    try:
        with lock.open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


class CodexStdio:
    """Adapt real App Server stdio for tests in a sandbox that denies socket binds."""

    def __init__(self, process):
        self.process = process

    async def send(self, request):
        self.process.stdin.write(request.encode() + b"\n")
        await self.process.stdin.drain()

    def __aiter__(self):
        return self

    async def __anext__(self):
        line = await self.process.stdout.readline()
        if not line:
            raise StopAsyncIteration
        return line

    async def close(self):
        self.process.stdin.close()


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        first = not self.server.command_sent
        vision = []
        text_inputs = []
        for message in request["input"]:
            if message.get("role") != "user":
                continue
            for part in message["content"]:
                if part["type"] == "input_text":
                    text_inputs.append(part["text"])
                    if "素材与对应要求" in part["text"]:
                        vision.append(part["text"])
                elif part["type"] == "input_image":
                    raw = base64.b64decode(part["image_url"].split(",", 1)[1])
                    with Image.open(io.BytesIO(raw)) as im:
                        vision.append(im.convert("RGB").getpixel((0, 0)))
        if self.server.review_id:
            self.server.review_trace = [str(v)[:300] for v in vision]
            for label, pixel in zip(vision, vision[1:]):
                if (
                    isinstance(label, str)
                    and self.server.review_id in label
                    and "只检查上一轮交付图" in label
                ):
                    self.server.review_pixel = pixel
        if first:
            # App Server can send tool definitions in a developer input item.
            tools = list(request.get("tools", []))
            for message in request["input"]:
                if message.get("type") == "additional_tools":
                    tools.extend(message.get("tools", []))
            namespaced_exec = any(
                tool.get("type") == "namespace"
                and tool["name"] == "functions"
                and any(entry["name"] == "exec" for entry in tool["tools"])
                for tool in tools
            )
            assert namespaced_exec or any(
                tool.get("name") == "exec_command" for tool in tools
            )
            self.server.command_sent = True
            self.server.vision = vision
            prompt = "\n".join(text_inputs)
            directory = re.search(r"(\/\S+\/\.bridge-output-[0-9a-f-]+)", prompt).group(
                1
            )
            red_file = re.search(r'"path": "([^"]+)"', prompt).group(1)
            copy = (
                "cp "
                + shlex.quote(red_file)
                + " "
                + shlex.quote(directory + "/result.png")
            )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        item = {
            "id": "msg_fixture",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {"type": "output_text", "text": "fixture result", "annotations": []}
            ],
        }
        if first:
            arguments = json.dumps(
                {
                    "cmd": "printf 'fixture result' > bridge-smoke.txt && " + copy,
                    "max_output_tokens": 50,
                }
            )
            item = {
                "id": "fc_fixture",
                "type": "function_call",
                "name": "exec_command",
                "call_id": "call_fixture",
                "arguments": arguments,
                "status": "completed",
            }
            if namespaced_exec:
                item = {
                    "id": "fc_fixture",
                    "type": "custom_tool_call",
                    "name": "exec",
                    "namespace": "functions",
                    "call_id": "call_fixture",
                    "input": f"text(await tools.exec_command({arguments}));",
                    "status": "completed",
                }
        response = {
            "id": "resp_fixture",
            "object": "response",
            "model": "gpt-5.3-codex",
            "status": "completed",
            "output": [item],
            "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        }
        events = [
            (
                "response.created",
                {"response": {**response, "status": "in_progress", "output": []}},
            ),
            (
                "response.output_item.added",
                {"output_index": 0, "item": {**item, "status": "in_progress"}},
            ),
        ]
        if not first:
            events.append(
                (
                    "response.output_text.delta",
                    {
                        "item_id": item["id"],
                        "output_index": 0,
                        "content_index": 0,
                        "delta": "fixture result",
                    },
                )
            )
        events.extend(
            [
                ("response.output_item.done", {"output_index": 0, "item": item}),
                ("response.completed", {"response": response}),
            ]
        )
        for kind, data in events:
            self.wfile.write(
                (
                    "event: "
                    + kind
                    + "\ndata: "
                    + json.dumps({"type": kind, **data})
                    + "\n\n"
                ).encode()
            )
        self.wfile.flush()


@unittest.skipUnless(shutil.which("codex"), "requires Codex CLI")
class RealResult(unittest.IsolatedAsyncioTestCase):
    async def assert_thread_released(self, api, thread, codex_state):
        async with asyncio.timeout(8):
            while True:
                status = (await api.thread(thread))["status"]["type"]
                if status == "notLoaded" and not writer_is_locked(codex_state, thread):
                    break
                await asyncio.sleep(0.1)

    async def test_real_terminal_turn_unloads_with_connection_still_open(self):
        with tempfile.TemporaryDirectory(prefix="codex-lock-fixture-") as temp:
            root = Path(temp).resolve()
            codex_state, workspace = root / "codex", root / "work"
            codex_state.mkdir()
            workspace.mkdir()
            (codex_state / "config.toml").write_text("""
model = "gpt-5.3-codex"
model_provider = "offline_fixture"
[model_providers.offline_fixture]
name = "Offline fixture"
base_url = "http://127.0.0.1:1/v1"
env_key = "GEMINI_BRIDGE_MISSING_TEST_KEY"
wire_api = "responses"
requires_openai_auth = false
""")
            env = {**os.environ, "CODEX_HOME": str(codex_state)}
            env.pop("GEMINI_BRIDGE_MISSING_TEST_KEY", None)
            proc = await asyncio.create_subprocess_exec(
                "codex",
                "app-server",
                "--stdio",
                cwd=root,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                store = Store(Settings(workspace, root / "state"))
                runs = Runs(store)
                worker = Worker(store)
                task = Tasks(store).create(OWNER, "lock fixture", "create")["task_id"]
                run = runs.dispatch(OWNER, task, 0, 0, "run", "offline fixture", 0)[
                    "run_id"
                ]
                with patch(
                    "bridge.codex.unix_connect",
                    AsyncMock(return_value=CodexStdio(proc)),
                ):
                    async with (
                        asyncio.timeout(20),
                        Codex(store.settings, worker.observe) as api,
                    ):
                        await worker.step(api)
                        with store.tx(False) as db:
                            thread, turn = db.execute(
                                "SELECT thread,turn FROM runs WHERE id=?", (run,)
                            ).fetchone()
                        self.assertEqual(runs.get(OWNER, run)["state"], "running")
                        await worker.reconcile_ready.wait()
                        # A terminal turn still holds the writer until Worker unsubscribes.
                        self.assertTrue(writer_is_locked(codex_state, thread))
                        await worker.step(api)
                        self.assertEqual(runs.get(OWNER, run)["state"], "failed")
                        await self.assert_thread_released(api, thread, codex_state)
                        self.assertEqual(
                            (await api.locate(thread, run, turn))["status"], "failed"
                        )
                        await api.recent_threads(5)
                        self.assertEqual(
                            (await api.thread(thread))["status"]["type"], "notLoaded"
                        )
                        self.assertFalse(writer_is_locked(codex_state, thread))

                        self.assertEqual(
                            (await api.thread(thread))["name"], "lock fixture"
                        )
                        retry = runs.resume(OWNER, run, 1, 1, "retry")["run_id"]
                        prepare = api.prepare

                        async def cancel_after_prepare(
                            thread_id, *, expected_workspace=None
                        ):
                            cwd = await prepare(
                                thread_id, expected_workspace=expected_workspace
                            )
                            self.assertTrue(writer_is_locked(codex_state, thread_id))
                            runs.cancel(OWNER, retry, "stop")
                            return cwd

                        with patch.object(
                            api, "prepare", side_effect=cancel_after_prepare
                        ):
                            await worker.step(api)
                        self.assertEqual(runs.get(OWNER, retry)["state"], "cancelled")
                        await self.assert_thread_released(api, thread, codex_state)
                        await api.archive_thread(thread)
                        archived = await api.call("thread/list", {"archived": True})
                        self.assertIn(thread, [item["id"] for item in archived["data"]])
                        self.assertIsNone(proc.returncode)
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.terminate()
                await proc.wait()

    async def test_worker_receives_report_from_real_codex(self):
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("GCB_TEST_TEMP_DIR", "/tmp"), prefix="bc-"
        ) as temp:
            root = Path(temp).resolve()
            workspace = root / "work"
            workspace.mkdir()
            home = root / "codex-home"
            home.mkdir()
            try:
                fixture = ThreadingHTTPServer(("127.0.0.1", 0), Responses)
            except PermissionError as exc:
                self.skipTest(f"Sandbox denies the loopback model fixture: {exc}")
            fixture.command_sent = False
            fixture.review_id = None
            fixture.review_pixel = None
            fixture.review_trace = []
            serving = threading.Thread(target=fixture.serve_forever, daemon=True)
            serving.start()
            (home / "config.toml").write_text(f"""
model = "gpt-5.3-codex"
model_provider = "fixture"
[model_providers.fixture]
name = "Local fixture"
base_url = "http://127.0.0.1:{fixture.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
""")
            cfg = root / "settings.toml"
            cfg.write_text(
                f'workspace="{workspace}"\nstate="{root / "state"}"\n'
                'default_codex_model=""\ndefault_codex_reasoning_effort=""\n'
            )
            command = ["-m", "bridge.cli", "--config", str(cfg)]
            backend = await asyncio.create_subprocess_exec(
                sys.executable,
                *command,
                "up",
                env={**os.environ, "CODEX_HOME": str(home)},
                stdout=-3,
                stderr=-3,
            )
            client = StdioServerParameters(
                command=sys.executable, args=[*command, "stdio"]
            )

            async def invoke(session, name, params):
                result = await session.call_tool(name, params)
                self.assertFalse(result.isError, result.content)
                return json.loads(result.content[0].text)

            try:
                async with asyncio.timeout(35):
                    async with (
                        stdio_client(client) as (read, write),
                        ClientSession(read, write) as session,
                    ):
                        await session.initialize()
                        task = (
                            await invoke(
                                session,
                                "create_task",
                                {"name": "fixture", "request_key": "new"},
                            )
                        )["task_id"]
                        refs = []
                        for color in ("red", "blue"):
                            buf = io.BytesIO()
                            Image.new("RGB", (32, 32), color).save(buf, format="PNG")
                            refs.append(
                                await invoke(
                                    session,
                                    "put_attachment",
                                    {
                                        "task_id": task,
                                        "name": "same-name.png",
                                        "mime": "image/png",
                                        "data_base64": base64.b64encode(
                                            buf.getvalue()
                                        ).decode(),
                                        "request_key": color,
                                    },
                                )
                            )
                        submitted = await invoke(
                            session,
                            "dispatch_plan",
                            {
                                "task_id": task,
                                "plan_version": 0,
                                "binding_version": 0,
                                "request_key": "go",
                                "final_plan": "Write bridge-smoke.txt in the test workspace with the text fixture result.",
                                "expected_revision": 0,
                                "assets": {
                                    "inputs": [
                                        {
                                            "attachment_id": r["attachment_id"],
                                            "instruction": note,
                                        }
                                        for r, note in zip(
                                            refs,
                                            ["修改目标", "仅作配色参考"],
                                            strict=True,
                                        )
                                    ],
                                    "outputs": [
                                        {
                                            "name": "result.png",
                                            "source_ids": [refs[0]["attachment_id"]],
                                        }
                                    ],
                                },
                            },
                        )
                    # A fresh client retrieves and reviews work after the planning client disconnects.
                    async with (
                        stdio_client(client) as (read, write),
                        ClientSession(read, write) as session,
                    ):
                        await session.initialize()
                        for _ in range(60):
                            outcome = await invoke(
                                session, "get_run", {"run_id": submitted["run_id"]}
                            )
                            if outcome["state"] in ("completed", "failed", "cancelled"):
                                break
                            await asyncio.sleep(0.4)
                        self.assertEqual(outcome["state"], "completed", outcome)
                        async with Codex(Settings.load(cfg)) as api:
                            (thread,) = await api.recent_threads(1)
                            await self.assert_thread_released(api, thread["id"], home)
                        paired = [
                            p
                            for p in fixture.vision
                            if isinstance(p, tuple)
                            or any(
                                r["attachment_id"] in p and '"instruction"' in p
                                for r in refs
                            )
                        ]
                        self.assertEqual(len(paired), 4, [str(x)[:220] for x in paired])
                        self.assertIn(refs[0]["attachment_id"], paired[0])
                        self.assertIn("修改目标", paired[0])
                        self.assertEqual(paired[1], (255, 0, 0))
                        self.assertIn(refs[1]["attachment_id"], paired[2])
                        self.assertIn("仅作配色参考", paired[2])
                        self.assertEqual(paired[3], (0, 0, 255))
                        output = outcome["report"]["attachments"][0]
                        self.assertEqual(
                            output["source_ids"], [refs[0]["attachment_id"]]
                        )
                        self.assertNotIn(
                            output["attachment_id"], [r["attachment_id"] for r in refs]
                        )
                        self.assertEqual(output["sha256"], refs[0]["sha256"])
                        preview = await session.call_tool(
                            "view_image_attachment",
                            {"task_id": task, "attachment_id": output["attachment_id"]},
                        )
                        self.assertFalse(preview.isError, preview.content)
                        meta, picture = preview.content
                        self.assertEqual(
                            json.loads(meta.text)["producing_run"], submitted["run_id"]
                        )
                        self.assertEqual(picture.type, "image")
                        with Image.open(
                            io.BytesIO(base64.b64decode(picture.data))
                        ) as im:
                            self.assertEqual(im.getpixel((0, 0)), (255, 0, 0))
                        self.assertIn("fixture result", outcome["report"]["summary"])
                        self.assertEqual(
                            (workspace / "bridge-smoke.txt").read_text(),
                            "fixture result",
                        )
                        self.assertTrue(
                            any(
                                c["exit_code"] == 0
                                for c in outcome["report"]["commands"]
                            )
                        )
                        history = await invoke(
                            session,
                            "read_codex_history",
                            {"task_id": task, "binding_version": 1},
                        )
                        self.assertIn("fixture result", str(history["turns"]))
                        final = await invoke(
                            session,
                            "review_run",
                            {
                                "run_id": submitted["run_id"],
                                "accept": True,
                                "note": "verified fixture output",
                                "request_key": "accept",
                            },
                        )
                        self.assertEqual(final["phase"], "complete")
                        fixture.review_id = output["attachment_id"]
                        current = await invoke(session, "get_task", {"task_id": task})
                        review = await invoke(
                            session,
                            "dispatch_plan",
                            {
                                "task_id": task,
                                "plan_version": current["plan"]["version"],
                                "binding_version": current["binding_version"],
                                "expected_revision": current["revision"],
                                "request_key": "followup",
                                "final_plan": "依据针对该图的反馈核对成果",
                                "assets": {
                                    "inputs": [
                                        {
                                            "attachment_id": fixture.review_id,
                                            "instruction": "只检查上一轮交付图",
                                        }
                                    ]
                                },
                            },
                        )
                        for _ in range(60):
                            result = await invoke(
                                session, "get_run", {"run_id": review["run_id"]}
                            )
                            if result["state"] in ("completed", "failed", "cancelled"):
                                break
                            await asyncio.sleep(0.3)
                        self.assertEqual(result["state"], "completed", result)
                        async with Codex(Settings.load(cfg)) as api:
                            await self.assert_thread_released(api, thread["id"], home)
                        self.assertEqual(
                            fixture.review_pixel, (255, 0, 0), fixture.review_trace
                        )
            finally:
                if backend.returncode is None:
                    backend.terminate()
                await backend.wait()
                await asyncio.to_thread(fixture.shutdown)
                fixture.server_close()
                serving.join()
