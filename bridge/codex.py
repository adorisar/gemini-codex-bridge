"""Codex App Server RPC over a private Unix WebSocket. Never infer turn identity from thread recency."""

import asyncio
import contextlib
import errno
import fcntl
import json
import logging
import re
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from uuid import UUID

from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed

from . import rollout
from .config import match_workspace
from .domain import DESKTOP_CHECK_ACTION, Fault, require

log = logging.getLogger(__name__)
MAX_MESSAGE_BYTES = 128 * 1024 * 1024
OVERSIZED_PAGE_COOLDOWN = 300
oversized_pages = OrderedDict()
TURN_PAGE_SIZE = 12
TURN_LOOKUP_PAGES = 12
THREAD_UNLOAD_DELAY_SECONDS = 1
THREAD_UNSUBSCRIBE_TIMEOUT = 3
DESKTOP_QUEUE_TIMEOUT = 20
DESKTOP_WAKE_TIMEOUT = 5.0
THREAD_LOCKED_ACTION = "目标线程正被 Codex Desktop 占用，请改用 delivery_mode='desktop_queue' 或在桌面端释放该线程后再派发"
QUEUE_RECEIPT = re.compile(
    r"^Queued message ([A-Za-z0-9_-]{1,128}) for thread ([a-f0-9-]{36})\.$",
    re.MULTILINE,
)
TURN_OUTCOMES = {
    "completed": "completed",
    "failed": "failed",
    "interrupted": "cancelled",
}


class RpcError(Exception):
    def __init__(self, error):
        self.payload = error if isinstance(error, dict) else {}
        super().__init__("Codex rejected the request")

    @property
    def thread_locked(self):
        message = self.payload.get("message")
        return (
            isinstance(message, str)
            and "already has an active writer" in message.casefold()
        )


class CodexDisconnected(ConnectionError):
    def __init__(self, close_code=None, transport_error=None):
        self.close_code = close_code
        self.transport_error = transport_error
        super().__init__("Codex connection closed")


class DesktopQueueError(Fault):
    def __init__(self, code, action, exit_code=None):
        self.exit_code = exit_code
        super().__init__(code, action)


def queue_rejected(stderr, thread):
    # A nonzero exit also covers lost replies. Only explicit pre-enqueue errors
    # allow a successor to submit again.
    if any(
        message in stderr
        for message in (
            "unrecognized subcommand 'queue'",
            "does not support thread/queue/add;",
            "cannot queue through an embedded app server",
        )
    ):
        return True
    return "thread/queue/add failed:" in stderr and (
        any(f"(code {code})" in stderr for code in (-32600, -32601, -32602))
        or f"no rollout found for thread id {thread}" in stderr
    )


async def open_desktop_thread(thread):
    if not isinstance(thread, str) or str(UUID(thread)) != thread:
        raise ValueError("Expected a canonical Codex thread UUID")
    child = None
    try:
        async with asyncio.timeout(DESKTOP_WAKE_TIMEOUT):
            child = await asyncio.create_subprocess_exec(
                "/usr/bin/open",
                "-g",
                f"codex://threads/{thread}",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return await child.wait()
    finally:
        if child is not None and child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                child.kill()
            await child.wait()


def run_prompt(run, plan, previous):
    prompt = (
        f"[bridge-run {run}]\n请在登记工作区按以下定稿实施并验证。报告实际改动、验证结果和剩余工作。\n"
        + plan
    )
    if previous:
        prompt += (
            "\n这是接续执行，先检查已有文件并核实上次进度，再执行剩余步骤。上次执行报告：\n"
            + previous
        )
    return prompt


def validate_workspace(registry, cwd, *, expected_workspace=None):
    workspace = registry.match_workspace(cwd)
    require(
        workspace is not None,
        "workspace_mismatch",
        "线程与登记工作区不一致",
    )
    require(
        not expected_workspace or str(workspace) == expected_workspace,
        "workspace_mismatch",
        "线程与任务的工作区不一致",
    )
    return workspace


def execution_cwd(registry, cwd, *, expected_workspace=None):
    workspace = validate_workspace(registry, cwd, expected_workspace=expected_workspace)
    try:
        resolved = Path(cwd).resolve()
    except (OSError, RuntimeError) as exc:
        raise Fault("workspace_mismatch", "线程工作目录不可访问") from exc
    require(
        registry.match_workspace(resolved) == workspace,
        "workspace_mismatch",
        "线程工作目录已移出登记工作区",
    )
    return str(resolved)


async def local_turn_page(registry, thread, *, path_hint=None, cwd=None, **query):
    def read():
        found_cwd = None

        def validate(candidate):
            nonlocal found_cwd
            validate_workspace(registry, candidate)
            found_cwd = candidate

        if path_hint and cwd:
            validate(cwd)
        path = rollout.find_rollout(thread, validate, path_hint if found_cwd else None)
        if path is None:
            return None
        return {**rollout.read_tail(path, **query), "cwd": found_cwd}

    try:
        return await asyncio.to_thread(read)
    except (FileNotFoundError, PermissionError):
        return None


class Codex:
    def __init__(self, settings, observe=None, *, store=None):
        self.settings = settings
        self.registry = store if store is not None else settings
        self.observe = observe
        self.seq = 0
        self.pending = {}
        self.socket = None
        self.disconnection = (None, None)
        self.rollout_paths = {}

    async def __aenter__(self):
        path = str(self.settings.state / "codex.sock")
        self.socket = await unix_connect(
            path,
            uri="ws://localhost/",
            max_size=MAX_MESSAGE_BYTES,
            open_timeout=5,
            close_timeout=2,
        )
        self.reader = asyncio.create_task(self._read())
        try:
            await self.call(
                "initialize",
                {
                    "clientInfo": {
                        "name": "gemini_codex_bridge",
                        "title": "Task bridge",
                        "version": "0.1.0",
                    },
                    "capabilities": None,
                },
            )
            await self.send({"method": "initialized"})
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *_):
        await self.socket.close()
        self.reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, ConnectionClosed):
            await self.reader

    async def send(self, message):
        try:
            await self.socket.send(json.dumps(message))
        except ConnectionClosed as exc:
            raise self.connection_error(exc) from exc

    def connection_error(self, exc=None):
        if isinstance(exc, CodexDisconnected):
            return exc
        closes = (exc.sent, exc.rcvd) if isinstance(exc, ConnectionClosed) else ()
        close = next((frame for frame in closes if frame and frame.code == 1009), None)
        close = close or next((frame for frame in closes if frame), None)
        return CodexDisconnected(
            close.code if close else getattr(self.socket, "close_code", None),
            type(exc).__name__ if exc is not None else None,
        )

    async def _read(self):
        failure = None
        try:
            async for raw in self.socket:
                msg = json.loads(raw)
                if not isinstance(msg, dict):
                    raise ValueError("Expected a Codex JSON-RPC object")
                if "method" in msg:
                    if self.observe:
                        self.observe(msg)
                    if "id" in msg and not self.observe:
                        await self.send(
                            {
                                "id": msg["id"],
                                "error": {
                                    "code": -32601,
                                    "message": "No interactive handler",
                                },
                            }
                        )
                elif (future := self.pending.get(msg.get("id"))) and not future.done():
                    if "error" in msg:
                        future.set_exception(RpcError(msg["error"]))
                    else:
                        result = msg.get("result", {})
                        if not isinstance(result, dict):
                            raise ValueError("Expected a Codex RPC result object")
                        future.set_result(result)
        except (ConnectionClosed, OSError, TypeError, ValueError) as exc:
            failure = self.connection_error(exc)
            log.warning(
                "Codex WebSocket reader stopped: exception=%s close_code=%s "
                "json_offset=%s message_limit=%d",
                failure.transport_error,
                failure.close_code,
                getattr(exc, "pos", None),
                MAX_MESSAGE_BYTES,
            )
        finally:
            failure = failure or self.connection_error()
            self.disconnection = (failure.close_code, failure.transport_error)
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(CodexDisconnected(*self.disconnection))

    async def call(self, method, params):
        self.seq += 1
        seq = self.seq
        future = asyncio.get_running_loop().create_future()
        self.pending[seq] = future
        try:
            if self.reader.done():
                raise CodexDisconnected(*self.disconnection)
            await self.send({"id": seq, "method": method, "params": params})
            return await asyncio.wait_for(future, 30)
        except (OSError, RpcError) as exc:
            exc.rpc_method = method
            raise
        finally:
            self.pending.pop(seq, None)
            if future.done() and not future.cancelled():
                future.exception()

    async def thread(self, thread_id, *, cache_rollout=True):
        thread = (
            await self.call(
                "thread/read", {"threadId": thread_id, "includeTurns": False}
            )
        )["thread"]
        require(thread["id"] == thread_id, "workspace_mismatch", "线程 ID 不一致")
        validate_workspace(self.registry, thread.get("cwd"))
        if cache_rollout:
            if thread.get("path"):
                self.rollout_paths[thread_id] = (thread["path"], thread["cwd"])
            else:
                self.rollout_paths.pop(thread_id, None)
        return thread

    async def local_page(self, thread, **query):
        path, cwd = self.rollout_paths.get(thread, (None, None))
        return await local_turn_page(
            self.registry, thread, path_hint=path, cwd=cwd, **query
        )

    async def thread_index_page(self, cursor=None):
        params = {
            "sortKey": "updated_at",
            "sortDirection": "desc",
            "useStateDbOnly": True,
            "limit": 100,
        }
        if cursor:
            params["cursor"] = cursor
        return await self.call("thread/list", params)

    async def recent_threads(self, limit):
        # Codex's cwd filter is exact. Filter the sorted index locally so that
        # nested project directories count and foreign threads don't use the limit.
        roots = self.registry.workspaces
        selected = {}
        cursors = set()
        cursor = None
        async with asyncio.timeout(20):
            while len(selected) < limit:
                page = await self.thread_index_page(cursor)
                for item in page["data"]:
                    if match_workspace(roots, item.get("cwd")) is not None:
                        selected.setdefault(item["id"], item)
                cursor = page.get("nextCursor")
                if not cursor or cursor in cursors:
                    break
                cursors.add(cursor)
        return list(selected.values())[:limit]

    async def new(self, *, cwd=None, model=None, reasoning_effort=None):
        cwd = (
            str(self.settings.workspace)
            if cwd is None
            else execution_cwd(self.registry, cwd)
        )
        params = {
            "cwd": cwd,
            "sandbox": "workspace-write",
            "approvalPolicy": "never",
            "ephemeral": False,
            "config": {"thread_unload_delay_secs": THREAD_UNLOAD_DELAY_SECONDS},
        }
        if model:
            params["model"] = model
        if reasoning_effort:
            params["config"]["model_reasoning_effort"] = reasoning_effort
        thread = (await self.call("thread/start", params))["thread"]
        require(
            thread.get("cwd") == cwd,
            "workspace_mismatch",
            "新线程工作区不一致",
        )
        return thread["id"]

    async def set_thread_name(self, thread_id, name):
        return await self.call("thread/name/set", {"threadId": thread_id, "name": name})

    async def archive_thread(self, thread_id):
        return await self.call("thread/archive", {"threadId": thread_id})

    async def prepare(self, thread_id, *, expected_workspace=None):
        thread = await self.thread(thread_id)
        require(thread["status"]["type"] != "active", "busy", "该线程有正在运行的轮次")
        cwd = execution_cwd(
            self.registry, thread["cwd"], expected_workspace=expected_workspace
        )
        workspace = validate_workspace(self.registry, cwd)
        params = {
            "threadId": thread_id,
            "cwd": cwd,
            "excludeTurns": True,
            "sandbox": "workspace-write",
            "approvalPolicy": "never",
            "config": {"thread_unload_delay_secs": THREAD_UNLOAD_DELAY_SECONDS},
        }
        try:
            reply = await self.call("thread/resume", params)
        except RpcError as exc:
            # The live server can own a brand-new thread before its first rollout exists.
            if (
                exc.payload.get("code") == -32600
                and exc.payload.get("message")
                == f"no rollout found for thread id {thread_id}"
                and (await self.page(thread_id, limit=1, items_view="notLoaded")).get(
                    "unmaterialized"
                )
            ):
                return cwd
            raise
        resumed = reply["thread"]
        require(
            resumed["id"] == thread_id
            and self.registry.match_workspace(resumed.get("cwd")) == workspace
            and Path(resumed["cwd"]) == Path(cwd),
            "workspace_mismatch",
            "恢复后的线程工作目录不一致",
        )
        require(
            resumed["status"]["type"] != "active",
            "busy",
            "该线程正由其他客户端使用",
        )
        return cwd

    async def materialize_desktop(self, thread):
        """Persist a fresh thread so Desktop can load it before its first turn."""
        try:
            await self.call(
                "thread/inject_items",
                {
                    "threadId": thread,
                    "items": [
                        {
                            "type": "message",
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "Worktree session initialized by the task bridge.",
                                }
                            ],
                        }
                    ],
                },
            )
        except RpcError as exc:
            raise Fault(
                "desktop_thread_unavailable",
                "无法保存新建桌面会话，请在 worktree 中打开并绑定 Codex Desktop 会话",
            ) from exc

    async def release(self, thread_id):
        """Unsubscribe this connection so the server can unload the idle thread."""
        async with asyncio.timeout(THREAD_UNSUBSCRIBE_TIMEOUT):
            result = await self.call("thread/unsubscribe", {"threadId": thread_id})
        status = result.get("status")
        require(
            status in ("unsubscribed", "notSubscribed", "notLoaded"),
            "protocol",
            "Codex 返回未知的线程释放状态",
        )
        return status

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
        prompt = run_prompt(run, plan, previous)
        options = {}
        if model:
            options["model"] = model
        if reasoning_effort:
            options["effort"] = reasoning_effort
        roots = []
        if cwd is not None:
            cwd = execution_cwd(self.registry, cwd)
            options["cwd"] = cwd
            workspace = validate_workspace(self.registry, cwd)
            if workspace != self.settings.workspace or cwd == str(workspace):
                roots.append(str(workspace))
        result = await self.call(
            "turn/start",
            {
                "threadId": thread,
                **options,
                "clientUserMessageId": run,
                "input": [
                    {"type": "text", "text": prompt, "text_elements": []},
                    *inputs,
                ],
                "approvalPolicy": "never",
                "sandboxPolicy": {
                    "type": "workspaceWrite",
                    "writableRoots": roots,
                    "networkAccess": False,
                    "excludeTmpdirEnvVar": True,
                    "excludeSlashTmp": True,
                },
            },
        )
        return result["turn"]["id"]

    async def queue_desktop(self, thread, run, plan, previous, inputs=(), *, cwd=None):
        """Submit one text message using the configured Mac user's Codex CLI."""
        prompt = run_prompt(run, plan, previous)
        for item in inputs:
            if item["type"] == "text":
                prompt += "\n\n" + item["text"]
        # File-backed streams keep control of the CLI lifetime even if a
        # daemon started by the CLI inherits a diagnostic stream.
        with contextlib.ExitStack() as capture:
            try:
                stdout = capture.enter_context(
                    tempfile.TemporaryFile(dir=self.settings.state)
                )
                stderr = capture.enter_context(
                    tempfile.TemporaryFile(dir=self.settings.state)
                )
                child = await asyncio.create_subprocess_exec(
                    self.settings.codex_desktop_cli,
                    "queue",
                    "--thread",
                    thread,
                    "--message",
                    prompt,
                    cwd=execution_cwd(self.registry, cwd)
                    if cwd
                    else self.settings.state,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                )
            except (OSError, ValueError) as exc:
                if getattr(exc, "errno", None) == errno.E2BIG:
                    raise DesktopQueueError(
                        "desktop_message_too_long", "缩短定稿或素材说明后再派发"
                    ) from exc
                raise DesktopQueueError(
                    "desktop_cli_unavailable", "检查本机 Codex CLI 路径与投递参数"
                ) from exc
            try:
                exit_code = await asyncio.wait_for(child.wait(), DESKTOP_QUEUE_TIMEOUT)
            except TimeoutError as exc:
                raise DesktopQueueError(
                    "desktop_queue_unconfirmed", DESKTOP_CHECK_ACTION
                ) from exc
            finally:
                if child.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        child.kill()
                    await child.wait()
            stdout.seek(0)
            stderr.seek(0)
            receipt = QUEUE_RECEIPT.search(stdout.read(65536).decode(errors="replace"))
            diagnostic = stderr.read(65536).decode(errors="replace")
        if receipt and receipt[2] == thread:
            return {"message_id": receipt[1], "exit_code": exit_code}
        if not receipt and exit_code == 0:
            return {"message_id": None, "exit_code": exit_code}
        if not receipt and exit_code > 0 and queue_rejected(diagnostic, thread):
            raise DesktopQueueError(
                "desktop_queue_rejected",
                "检查 Codex Desktop 会话和 CLI 版本",
                exit_code,
            )
        raise DesktopQueueError(
            "desktop_queue_unconfirmed", DESKTOP_CHECK_ACTION, exit_code
        )

    async def page(self, thread, cursor=None, *, limit=12, items_view="full"):
        key = (self.settings.state, thread)
        require(
            items_view != "full" or oversized_pages.get(key, 0) <= time.monotonic(),
            "codex_history_too_large",
            "Codex 历史响应超过上限，请等待本地历史可用后重试",
        )
        try:
            return await self.call(
                "thread/turns/list",
                {
                    "threadId": thread,
                    "cursor": cursor,
                    "limit": limit,
                    "itemsView": items_view,
                },
            )
        except CodexDisconnected as exc:
            if exc.close_code == 1009 and items_view == "full":
                oversized_pages[key] = time.monotonic() + OVERSIZED_PAGE_COOLDOWN
                oversized_pages.move_to_end(key)
                if len(oversized_pages) > 256:
                    oversized_pages.popitem(last=False)
            raise
        except RpcError as exc:
            message = exc.payload.get("message", "")
            if (
                cursor is None
                and exc.payload.get("code") == -32600
                and f"thread {thread} is not materialized yet" in message
                and "before first user message" in message
            ):
                return {"data": [], "nextCursor": None, "unmaterialized": True}
            raise

    async def has_external_turns(self, thread, known):
        local = await self.local_page(thread, limit=min(len(known) + 1, TURN_PAGE_SIZE))
        if local is not None:
            # An incomplete scan cannot prove that the thread contains no private turns.
            return bool(
                local["nextCursor"]
                or local["truncated"]
                or any(t["id"] not in known for t in local["data"])
            )
        cursor = None
        for _ in range(TURN_LOOKUP_PAGES):
            page = await self.page(thread, cursor, limit=100, items_view="notLoaded")
            if any(t["id"] not in known for t in page["data"]):
                return True
            cursor = page.get("nextCursor")
            if not cursor:
                return False
        return True

    async def latest_turn(self, thread):
        local = await self.local_page(thread)
        if local is not None:
            if local["data"]:
                return local["data"][0]["id"]
            require(not local["truncated"], "unknown_turn", "无法核对最近的桌面轮次")
            return ""
        try:
            page = await self.page(thread, limit=1, items_view="notLoaded")
        except CodexDisconnected as exc:
            if exc.close_code != 1009:
                raise
            page = await self.local_page(thread)
            if not page or not page["data"]:
                raise
        return page["data"][0]["id"] if page["data"] else ""

    async def locate(self, thread, run, turn, *, after_turn=None):
        query = (
            {"turn_id": turn}
            if turn
            else {"run": run, "after_turn": after_turn, "limit": 2}
        )
        local = await self.local_page(thread, **query)
        if local is not None:
            return await self.locate_local(thread, local, after_turn)
        try:
            return await self.locate_rpc(thread, run, turn, after_turn=after_turn)
        except CodexDisconnected as exc:
            if exc.close_code != 1009:
                raise
            local = await self.local_page(thread, **query)
            if local is None:
                raise
            return await self.locate_local(thread, local, after_turn)

    async def locate_local(self, thread, page, after_turn):
        matches = page["data"]
        require(len(matches) <= 1, "ambiguous", "需人工核对重复轮次标记")
        if not matches or (after_turn and not page["anchor"]):
            return None
        turn = matches[0]
        if not turn["rollout_terminal"]:
            # An exact metadata match can supply a terminal status when the
            # rollout still contains only the start (e.g. an interrupted writer).
            try:
                candidate, _ = await self.turn_metadata(thread, turn["id"])
            except CodexDisconnected as exc:
                if exc.close_code != 1009:
                    raise
            else:
                if candidate and candidate["status"] in TURN_OUTCOMES:
                    turn["status"] = candidate["status"]
                    turn["truncated"] = True
                    if candidate.get("error"):
                        turn["error"] = candidate["error"]
        return turn

    async def turn_metadata(self, thread, turn):
        cursor = None
        for _ in range(TURN_LOOKUP_PAGES):
            page = await self.page(
                thread, cursor, limit=TURN_PAGE_SIZE, items_view="notLoaded"
            )
            for index, candidate in enumerate(page["data"]):
                if candidate["id"] == turn:
                    return candidate, (cursor, index)
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return None, None

    async def locate_rpc(self, thread, run, turn, *, after_turn=None):
        if not turn:
            return await self.locate_unacknowledged(thread, run, after_turn=after_turn)
        candidate, position = await self.turn_metadata(thread, turn)
        if candidate is None or candidate["status"] not in TURN_OUTCOMES:
            return candidate
        cursor, index = position
        if index:
            # Use a cursor immediately before this turn.
            prefix = await self.page(
                thread, cursor, limit=index, items_view="notLoaded"
            )
            cursor = prefix.get("nextCursor")
            if not cursor:
                return None
        hydrated = (await self.page(thread, cursor, limit=1))["data"]
        # New turns can move the first page between requests.
        if len(hydrated) == 1 and hydrated[0]["id"] == turn:
            return hydrated[0]
        return None

    async def locate_unacknowledged(self, thread, run, *, after_turn=None):
        cursor = None
        found = None
        for _ in range(TURN_LOOKUP_PAGES * TURN_PAGE_SIZE):
            if after_turn:
                head = await self.page(thread, cursor, limit=1, items_view="notLoaded")
                if not head["data"] or head["data"][0]["id"] == after_turn:
                    return found
            page = await self.page(thread, cursor, limit=1)
            if after_turn and (
                len(page["data"]) != 1 or page["data"][0]["id"] != head["data"][0]["id"]
            ):
                # A new turn moved the page while its items were being read.
                return None
            for candidate in page["data"]:
                if owns(candidate, run):
                    require(found is None, "ambiguous", "需人工核对重复轮次标记")
                    found = candidate
            cursor = page.get("nextCursor")
            if not cursor:
                return found
        return None

    async def desktop_turn_running(self, thread, turn):
        """Resolve an interrupted status read from another process's rollout."""
        if any(
            is_abort_marker(part.get("text", ""))
            for item in turn.get("items", [])
            if item["type"] == "userMessage"
            for part in item.get("content", [])
            if part.get("type") == "text"
        ):
            return False
        if turn.get("rollout_terminal"):
            return False
        if "rollout_terminal" not in turn:
            await self.thread(thread)
            local = await self.local_page(thread, turn_id=turn["id"])
            if local and any(t["status"] == "interrupted" for t in local["data"]):
                return False

        home = rollout.codex_home()
        lock = home / "thread-writer-locks" / f"{thread}.lock"
        try:
            handle = lock.open("rb")
        except FileNotFoundError:
            return False
        with handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle, fcntl.LOCK_UN)
        return False


def is_abort_marker(text):
    text = text.strip()
    return text == "<turn_aborted>" or (
        text.startswith("<turn_aborted>") and text.endswith("</turn_aborted>")
    )


def owns(turn, run):
    for item in turn.get("items", []):
        if item["type"] == "userMessage":
            if item.get("clientId") == run:
                return True
            if any(
                x.get("type") == "text"
                and x.get("text", "").startswith(f"[bridge-run {run}]\n")
                for x in item.get("content", [])
            ):
                return True
    return False


def report(turn):
    messages, changes, commands = [], [], []
    for item in turn.get("items", []):
        if item["type"] == "agentMessage":
            messages.append(item.get("text", "")[:20000])
        elif item["type"] == "fileChange":
            changes.extend(
                x.get("path") for x in item.get("changes", []) if x.get("path")
            )
        elif item["type"] == "commandExecution":
            commands.append(
                {
                    "command": item.get("command", "")[:1000],
                    "exit_code": item.get("exitCode"),
                    "status": item.get("status"),
                }
            )
    return {
        "summary": messages[-1] if messages else "",
        "files": changes[:200],
        "commands": commands[-50:],
        "codex_status": turn["status"],
        **({"truncated": True} if turn.get("truncated") else {}),
    }
