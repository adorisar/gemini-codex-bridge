"""Google Antigravity ACP v1 over the child process's stdio."""

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

from .agy_errors import ACTIONS, AgyRpcError, product_notice
from .agy_transport import AcpTransport, FrameError
from .codex import execution_cwd
from .domain import Fault, require
from .produced_files import MAX_FILES
from .workspace_paths import relative_path

log = logging.getLogger(__name__)
AGY_PREFIX = "agy:"
PERMISSION_REQUEST = "session/request_permission"
PERMISSION_CANCELLED = {"outcome": {"outcome": "cancelled"}}
RPC_TIMEOUT = 15
CLOSE_TIMEOUT = 1.5
MAX_FRAME = 64 * 1024**2
MAX_NOISE_LINES = 32
MAX_SESSION_PAGES = 16
MAX_REPLAY_MESSAGES = 1024
MAX_HISTORY_MESSAGE_CHARS = 8000
MAX_REPLY_CHARS = 20_000
MAX_PERMISSION_DETAILS = 32_000
MAX_PERMISSION_REQUESTS = 16
MAX_PERMISSION_OPTIONS = 24
TOOL_FIELDS = ("kind", "name", "title", "locations", "rawInput")
STOP_REASONS = {
    "end_turn": ("completed", None, None),
    "cancelled": ("cancelled", None, None),
    "max_tokens": ("failed", "agy_limit", "缩小任务范围后再接续"),
    "max_turn_requests": ("failed", "agy_limit", "拆分任务后再接续"),
    "refusal": ("failed", "agy_refusal", "检查 Antigravity 的回复后调整计划"),
}


def binding_ref(session_id):
    return AGY_PREFIX + session_id


class AgyDisconnected(ConnectionError):
    def __init__(self, method, transport_error=None, *, before_write=False):
        self.rpc_method = method
        self.transport_error = transport_error
        self.before_write = before_write
        super().__init__("Antigravity ACP connection closed")


class OutgoingFrameError(Fault):
    def __init__(self, method):
        self.rpc_method = method
        super().__init__("agy_payload", "缩小 ACP 输入或去除编码无效的内容")


@dataclass
class ToolUpdate:
    status: str = "pending"
    details: dict | None = field(default_factory=dict)
    revision: int = 0
    diffs: dict = field(default_factory=dict)


class SessionTranscript:
    def __init__(self, limit):
        self.messages = deque(maxlen=limit)
        self.last_key = None
        self.truncated = False

    def record(self, role, message_id, content):
        if (
            not isinstance(content, dict)
            or content.get("type") != "text"
            or not isinstance(text := content.get("text"), str)
            or not text
        ):
            return
        if not isinstance(message_id, str) or not 0 < len(message_id) <= 512:
            message_id = None
        key = (role, message_id)
        if key != self.last_key:
            self.truncated |= len(self.messages) == self.messages.maxlen
            self.last_key = key
            self.messages.append({"role": role, "text": ""})
        message = self.messages[-1]
        remaining = MAX_HISTORY_MESSAGE_CHARS - len(message["text"])
        self.truncated |= len(text) > remaining
        message["text"] += text[:remaining]


def read_message(frame):
    try:
        packet = json.loads(frame.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        if frame.lstrip().startswith(b"{"):
            raise FrameError("malformed_jsonrpc") from exc
        return None
    if not isinstance(packet, dict) or "jsonrpc" not in packet:
        return None
    if packet["jsonrpc"] != "2.0":
        raise FrameError("invalid_jsonrpc_version")
    return packet


def permission_options(options):
    if not isinstance(options, list) or not 1 <= len(options) <= MAX_PERMISSION_OPTIONS:
        return {}
    choices, seen = {}, set()
    for option in options:
        if not isinstance(option, dict):
            return {}
        key, name, kind = option.get("optionId"), option.get("name"), option.get("kind")
        if (
            not isinstance(key, str)
            or not 0 < len(key) <= 512
            or key in seen
            or not isinstance(name, str)
            or len(name) > 2000
        ):
            return {}
        seen.add(key)
        if kind in ("allow_once", "reject_once"):
            choices[key] = {"optionId": key, "kind": kind, "name": name}
    return choices


def updated_at(entry):
    try:
        value = datetime.fromisoformat(entry["updated_at"])
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class AgyAcp:
    def __init__(
        self, settings, observe=None, wake=None, *, store=None, workspace=None
    ):
        self.settings = settings
        self.registry = store if store is not None else settings
        self.workspace = workspace
        self.cwd = (
            execution_cwd(self.registry, workspace, expected_workspace=workspace)
            if workspace
            else str(settings.workspace)
        )
        self.observe = observe
        self.wake = wake
        self.requests = {}
        self.sequence = 0
        self.transport_error = None
        self.reader = None
        self.write_lock = asyncio.Lock()
        self.closing = False
        self.cancelling = False
        self.session_id = None
        self.prompt_id = None
        self.prompt_reply = None
        self.replay = None
        self.replay_incomplete = False
        self.transcript = None
        self.message = []
        self.remaining = MAX_REPLY_CHARS
        self.prompt_at = None
        self.first_text_at = None
        self.finished_at = None
        self.tools = {}
        self.diff_count = 0
        self.permissions = {}

    async def __aenter__(self):
        self.settings.require_executor("agy")
        try:
            self.transport = AcpTransport(self.settings.agy, self.cwd)
        except OSError as exc:
            raise AgyDisconnected("initialize", type(exc).__name__) from exc
        try:
            self.transport.setup()
            self.reader = asyncio.create_task(self.read())
            info = await self.call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {
                        "name": "gemini_codex_bridge",
                        "title": "Task bridge",
                        "version": "0.1.0",
                    },
                },
            )
            version = info.get("protocolVersion")
            require(
                type(version) is int and version == 1, "agy_protocol", "需要 ACP v1"
            )
            self.capabilities = info.get("agentCapabilities") or {}
            require(
                isinstance(self.capabilities, dict), "agy_protocol", "ACP 能力格式无效"
            )
            self.session_caps = self.capabilities.get("sessionCapabilities") or {}
            self.prompt_caps = self.capabilities.get("promptCapabilities") or {}
            require(
                isinstance(self.session_caps, dict)
                and isinstance(self.prompt_caps, dict),
                "agy_protocol",
                "ACP 会话或提示词能力格式无效",
            )
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_):
        cleanup = asyncio.create_task(self.close())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def close(self):
        self.closing = True
        try:
            if self.connected and self.session_id:
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await self.cancel()
                    for ident in tuple(self.permissions):
                        await self.reply_permission(ident, PERMISSION_CANCELLED)
                    if self.supports("close"):
                        await self.call("session/close", {"sessionId": self.session_id})
        except (OSError, Fault) as exc:
            if not isinstance(exc, AgyRpcError) or exc.rpc_code != -32002:
                log.warning(
                    "Antigravity ACP session cleanup: exception=%s", type(exc).__name__
                )
        finally:
            if self.reader is not None:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
            await self.transport.close()
            self.permissions.clear()

    @property
    def connected(self):
        return (
            self.reader is not None
            and not self.reader.done()
            and self.transport_error is None
        )

    async def write_frame(self, message):
        method = message.get("method")
        if not self.connected:
            raise AgyDisconnected(method, self.transport_error, before_write=True)
        try:
            frame = json.dumps(
                {"jsonrpc": "2.0", **message}, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        except (UnicodeError, RecursionError) as exc:
            raise OutgoingFrameError(method) from exc
        if len(frame) > MAX_FRAME:
            raise OutgoingFrameError(method)
        try:
            await self.transport.write(frame)
            await self.transport.write(b"\n")
        except asyncio.CancelledError:
            self.transport_error = "interrupted_frame"
            raise
        except OSError as exc:
            self.transport_error = type(exc).__name__
            raise AgyDisconnected(method, self.transport_error) from exc

    async def send(self, message):
        try:
            async with asyncio.timeout(RPC_TIMEOUT), self.write_lock:
                await self.write_frame(message)
        except TimeoutError as exc:
            exc.rpc_method = message.get("method")
            raise

    def request(self, method, params):
        self.sequence += 1
        ident = self.sequence
        reply = asyncio.get_running_loop().create_future()
        self.requests[ident] = reply
        return {"id": ident, "method": method, "params": params}, reply

    def result(self, method, message):
        if message is None:
            raise AgyDisconnected(method, self.transport_error)
        if "error" in message:
            error = message["error"]
            require(
                "result" not in message
                and isinstance(error, dict)
                and type(error.get("code")) is int
                and isinstance(error.get("message"), str),
                "agy_protocol",
                "ACP 错误回包格式无效",
            )
            raise AgyRpcError(method, error)
        result = message.get("result")
        require(isinstance(result, dict), "agy_protocol", "ACP 回包格式无效")
        return result

    async def call(self, method, params):
        if not self.connected:
            raise AgyDisconnected(method, self.transport_error)
        message, reply = self.request(method, params)
        started = time.monotonic()
        try:
            async with asyncio.timeout(RPC_TIMEOUT):
                await self.send(message)
                return self.result(method, await reply)
        except TimeoutError as exc:
            exc.rpc_method = method
            raise
        finally:
            self.requests.pop(message["id"], None)
            log.debug(
                "Antigravity ACP RPC method=%s seconds=%.3f",
                method,
                time.monotonic() - started,
            )

    def matches(self, params):
        return (
            self.session_id is not None
            and isinstance(params, dict)
            and params.get("sessionId") == self.session_id
        )

    @property
    def prompting(self):
        return self.prompt_reply is not None and not self.prompt_reply.done()

    async def receive_request(self, message):
        if message["method"] == PERMISSION_REQUEST:
            params = message.get("params")
            if message["id"] in self.permissions:
                raise FrameError("duplicate_permission_id")
            if (
                self.observe
                and self.prompting
                and not self.closing
                and not self.cancelling
                and self.matches(params)
                and self.queue_permission(message["id"], params)
            ):
                if self.wake:
                    self.wake()
                return
            response = {"result": PERMISSION_CANCELLED}
        else:
            response = {"error": {"code": -32601, "message": "Capability unavailable"}}
        await self.send({"id": message["id"], **response})

    def queue_permission(self, rpc_id, params):
        if len(self.permissions) >= MAX_PERMISSION_REQUESTS:
            return False
        tool = params.get("toolCall")
        choices = permission_options(params.get("options"))
        if not isinstance(tool, dict) or not choices:
            return False
        ident = tool.get("toolCallId")
        if not isinstance(ident, str) or not 0 < len(ident) <= 512:
            return False
        current = self.tools.get(ident)
        if current and (current.details is None or current.status != "pending"):
            return False
        details = {**(current.details if current else {}), "toolCallId": ident}
        details.update(
            {
                key: tool[key]
                for key in (*TOOL_FIELDS, "content")
                if tool.get(key) is not None
            }
        )
        if len(details) == 1 or len(json.dumps(details)) > MAX_PERMISSION_DETAILS:
            return False
        self.permissions[rpc_id] = (
            ident,
            current.revision if current else None,
            choices,
        )
        self.observe(
            {
                "id": rpc_id,
                "method": PERMISSION_REQUEST,
                "params": {
                    "sessionId": self.session_id,
                    "toolCall": details,
                    "options": list(choices.values()),
                },
            }
        )
        return True

    async def reply_permission(self, ident, result, *, recheck=None):
        async with asyncio.timeout(RPC_TIMEOUT), self.write_lock:
            tracked = self.permissions.pop(ident, None)
            if not tracked or not self.connected:
                return False
            tool, revision, options = tracked
            current = self.tools.get(tool)
            choice = options.get(result["outcome"].get("optionId"))
            unchanged = (current is None and revision is None) or (
                current is not None
                and current.revision == revision
                and current.status == "pending"
            )
            permitted = (
                not self.cancelling
                and not self.closing
                and self.prompting
                and unchanged
                and choice is not None
                and (
                    choice["kind"] == "reject_once"
                    or (recheck is not None and recheck())
                )
            )
            outcome = result if permitted else PERMISSION_CANCELLED
            await self.write_frame({"id": ident, "result": outcome})
            return outcome == result

    async def read(self):
        noise = 0
        try:
            async for frame in self.transport.frames(MAX_FRAME):
                if (message := read_message(frame)) is None:
                    noise += 1
                    if noise > MAX_NOISE_LINES:
                        raise FrameError("stdout_noise_limit")
                    continue
                method, ident = message.get("method"), message.get("id")
                if isinstance(method, str):
                    if (
                        "result" in message
                        or "error" in message
                        or (isinstance(ident, str) and len(ident) > 512)
                    ):
                        raise FrameError("invalid_jsonrpc_request")
                    if type(ident) in (str, int):
                        await self.receive_request(message)
                    elif "id" not in message and method == "session/update":
                        self.update(message.get("params"))
                elif (
                    type(ident) is int
                    and (reply := self.requests.get(ident))
                    and not reply.done()
                ):
                    reply.set_result(message)
                    if ident == self.prompt_id:
                        self.finished_at = time.monotonic()
                        if self.wake:
                            self.wake()
        except (OSError, ValueError, Fault, RecursionError) as exc:
            self.transport_error = (
                str(exc) if isinstance(exc, FrameError) else type(exc).__name__
            )
            log.warning("Antigravity ACP stdio closed: %s", self.transport_error)
        finally:
            for reply in self.requests.values():
                if not reply.done():
                    reply.set_result(None)
            if self.wake:
                self.wake()

    def supports(self, capability):
        return isinstance(self.session_caps.get(capability), dict)

    async def sessions(self):
        require(self.supports("list"), "agy_capability", "此 ACP 实例不支持会话发现")
        for workspace in self.registry.workspaces:
            async for item in self.sessions_at(workspace):
                yield item

    async def sessions_at(self, workspace):
        params = {"cwd": str(workspace)}
        cursors = set()
        for _ in range(MAX_SESSION_PAGES):
            page = await self.call("session/list", params)
            require(
                isinstance(page.get("sessions"), list),
                "agy_protocol",
                "ACP 会话列表格式无效",
            )
            for item in page["sessions"]:
                if not isinstance(item, dict):
                    continue
                if self.registry.match_workspace(item.get("cwd")) is None:
                    continue
                if item.get("additionalDirectories") not in (None, []):
                    continue
                ident = item.get("sessionId")
                if isinstance(ident, str) and 0 < len(ident) <= 512:
                    yield item
            cursor = page.get("nextCursor")
            if (
                not isinstance(cursor, str)
                or not 0 < len(cursor) <= 8192
                or cursor in cursors
            ):
                break
            cursors.add(cursor)
            params["cursor"] = cursor

    async def recent_sessions(self, limit):
        latest = {}
        async with asyncio.timeout(20):
            async for item in self.sessions():
                ident = item["sessionId"]
                title, updated = item.get("title"), item.get("updatedAt")
                workspace = self.registry.match_workspace(item["cwd"])
                if workspace is None:
                    continue
                row = {
                    "session_id": ident,
                    "title": " ".join(title[:500].split())[:160]
                    if isinstance(title, str)
                    else "",
                    "updated_at": updated[:80] if isinstance(updated, str) else None,
                    "workspace": str(workspace),
                }
                if ident not in latest or updated_at(row) > updated_at(latest[ident]):
                    latest[ident] = row
                if len(latest) > limit:
                    latest.pop(min(latest, key=lambda key: updated_at(latest[key])))
        return sorted(latest.values(), key=updated_at, reverse=True)

    async def check_session(self, session_id):
        async with asyncio.timeout(20):
            async for item in self.sessions():
                if item["sessionId"] == session_id:
                    return item["cwd"]
        raise Fault("agy_session", "该会话未出现在登记工作区的 Antigravity 列表中")

    async def read_history(self, session_id, limit):
        self.cwd = execution_cwd(self.registry, await self.check_session(session_id))
        self.session_id = session_id
        self.transcript = transcript = SessionTranscript(limit)
        try:
            await self._load_session()
            return {
                "messages": list(transcript.messages),
                "truncated": transcript.truncated,
            }
        finally:
            self.transcript = None
            # Release the temporary process without closing the session by ID.
            self.session_id = None

    def scope_params(self, session_id=None):
        params = {"cwd": self.cwd, "mcpServers": []}
        if self.supports("additionalDirectories"):
            params["additionalDirectories"] = []
        if session_id is not None:
            params["sessionId"] = session_id
        return params

    async def new(self):
        result = await self.call("session/new", self.scope_params())
        ident = result.get("sessionId")
        require(
            isinstance(ident, str) and 0 < len(ident) <= 512,
            "agy_protocol",
            "ACP 会话 ID 无效",
        )
        self.session_id = ident
        return binding_ref(ident)

    async def prepare(self, thread, *, private=False):
        require(
            thread.startswith(AGY_PREFIX) and len(thread) > len(AGY_PREFIX),
            "agy_session",
            "AGY 绑定无效",
        )
        session_id = thread.removeprefix(AGY_PREFIX)
        # Bridge-created sessions were opened in self.cwd. Verify their recorded
        # directory when a workspace was specified and the agent supports listing.
        if private or (self.workspace and self.supports("list")):
            self.cwd = execution_cwd(
                self.registry,
                await self.check_session(session_id),
                expected_workspace=self.workspace,
            )
        self.session_id = session_id
        if self.supports("resume") and (
            private or self.capabilities.get("loadSession") is not True
        ):
            await self.call("session/resume", self.scope_params(self.session_id))
        else:
            self.replay = {}
            await self._load_session()
        return self.cwd

    async def _load_session(self):
        require(
            self.capabilities.get("loadSession") is True,
            "agy_capability",
            "此 ACP 实例无法载入会话",
        )
        await self.call("session/load", self.scope_params(self.session_id))

    async def has_external_turns(self, thread, known):
        if self.replay is None or self.replay_incomplete:
            return True
        markers = {f"[bridge-run {run}]" for run in known}
        actual = {
            text.split("\n", 1)[0] for text in self.replay.values() if "\n" in text
        }
        return actual != markers or len(self.replay) != len(markers)

    def record_user_message(self, update, content):
        ident = update.get("messageId")
        if isinstance(ident, str) and len(ident) > 512:
            self.replay_incomplete = True
            return
        if not isinstance(ident, str) or not ident:
            ident = len(self.replay)
        if ident not in self.replay and len(self.replay) >= MAX_REPLAY_MESSAGES:
            self.replay_incomplete = True
            return
        previous = self.replay.setdefault(ident, "")
        text = content.get("text")
        if (
            content.get("type") == "text"
            and isinstance(text, str)
            and "\n" not in previous
        ):
            self.replay[ident] = previous + text[: max(0, 80 - len(previous))]

    def check_inputs(self, inputs):
        for block_type, capability, description in (
            ("image", "image", "图片"),
            ("resource", "embeddedContext", "内嵌文件"),
        ):
            require(
                not any(item["type"] == block_type for item in inputs)
                or self.prompt_caps.get(capability) is True,
                "agy_capability",
                f"此 ACP 实例不支持{description}输入",
            )

    async def start(self, thread, run, plan, previous, inputs=()):
        require(
            self.session_id and thread == binding_ref(self.session_id),
            "agy_session",
            "ACP 会话与绑定不一致",
        )
        require(
            self.prompt_reply is None,
            "agy_protocol",
            "每条桥接执行只提交一次 ACP prompt",
        )
        prompt = (
            f"[bridge-run {run}]\n请在登记工作区按以下定稿实施并验证。报告实际改动、验证结果和剩余工作。\n"
            + plan
        )
        if previous:
            prompt += "\n先核对已有改动。上次执行报告：\n" + previous
        labels = [item["text"] for item in inputs if item["type"] == "text"]
        if labels:
            prompt += "\n以下是随后素材块的对应说明，顺序一致。\n" + "\n".join(labels)
        blocks = [
            {"type": "text", "text": prompt},
            *(item for item in inputs if item["type"] != "text"),
        ]
        packet, self.prompt_reply = self.request(
            "session/prompt", {"sessionId": self.session_id, "prompt": blocks}
        )
        self.prompt_id = packet["id"]
        self.prompt_at = time.monotonic()
        await self.send(packet)
        return run

    def update(self, params):
        if not self.matches(params) or not isinstance(
            update := params.get("update"), dict
        ):
            return
        kind = update.get("sessionUpdate")
        content = update.get("content")
        if self.transcript is not None and kind in (
            "user_message_chunk",
            "agent_message_chunk",
        ):
            role = "user" if kind == "user_message_chunk" else "assistant"
            self.transcript.record(role, update.get("messageId"), content)
        if self.replay is not None and self.prompt_reply is None:
            if kind == "user_message_chunk":
                self.record_user_message(
                    update, content if isinstance(content, dict) else {}
                )
            elif kind in ("compaction_update", "compaction_summary_chunk"):
                self.replay_incomplete = True
        if not self.prompting:
            return
        if (
            kind == "agent_message_chunk"
            and isinstance(content, dict)
            and content.get("type") == "text"
        ):
            if (
                self.remaining
                and isinstance(chunk := content.get("text"), str)
                and chunk
            ):
                if self.first_text_at is None:
                    self.first_text_at = time.monotonic()
                chunk = chunk[: self.remaining]
                self.message.append(chunk)
                self.remaining -= len(chunk)
        elif kind in ("tool_call", "tool_call_update"):
            self.record_tool_update(update)

    def record_tool_update(self, update):
        ident = update.get("toolCallId")
        if not isinstance(ident, str) or not 0 < len(ident) <= 512:
            return
        if ident not in self.tools and len(self.tools) >= MAX_FILES:
            return
        tool = self.tools.setdefault(ident, ToolUpdate())
        status = update.get("status")
        if status in ("pending", "in_progress", "completed", "failed"):
            tool.status = status
        elif status is not None:
            tool.status = "unknown"
        if tool.status in ("completed", "failed"):
            tool.details = None
        elif tool.details is not None:
            preview = {
                **tool.details,
                **{
                    key: update[key]
                    for key in TOOL_FIELDS
                    if update.get(key) is not None
                },
            }
            if preview != tool.details:
                tool.revision += 1
                tool.details = (
                    preview
                    if len(json.dumps(preview)) <= MAX_PERMISSION_DETAILS
                    else None
                )
        if tool.status == "failed":
            self.diff_count -= len(tool.diffs)
            tool.diffs.clear()
            return
        content = update.get("content")
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "diff":
                    continue
                if path := relative_path(
                    self.registry.match_workspace(self.cwd),
                    item.get("path"),
                    cwd=self.cwd,
                ):
                    if path not in tool.diffs:
                        if self.diff_count >= MAX_FILES * 2:
                            continue
                        self.diff_count += 1
                    tool.diffs[path] = (
                        "delete"
                        if item.get("newText") is None
                        else "add"
                        if item.get("oldText") is None
                        else "update"
                    )

    async def cancel(self):
        if not self.prompting or self.cancelling:
            return False
        self.cancelling = True
        await self.send(
            {"method": "session/cancel", "params": {"sessionId": self.session_id}}
        )
        for ident in tuple(self.permissions):
            await self.reply_permission(ident, PERMISSION_CANCELLED)
        return True

    def completion(self):
        if self.prompting:
            return None
        try:
            response = self.result("session/prompt", self.prompt_reply.result())
        except AgyRpcError as exc:
            if exc.rpc_code == -32800 and self.cancelling:
                reason, state, code, action = "cancelled", "cancelled", None, None
            elif exc.rejected:
                reason = "rpc_rejected"
                state, code, action = "failed", exc.code, exc.action
            else:
                raise
        else:
            reason = response.get("stopReason")
            require(
                isinstance(reason, str) and reason in STOP_REASONS,
                "agy_protocol",
                "ACP 未返回已知的结束原因",
            )
            state, code, action = STOP_REASONS[reason]
        require(not self.permissions, "agy_protocol", "ACP 结束时仍有未答复的权限请求")
        summary = "".join(self.message)
        retry_at = None
        if state != "cancelled":
            notice, delay = product_notice(summary)
            if notice and reason != "rpc_rejected":
                state, code, action = "failed", notice, ACTIONS[notice]
                reason, summary = "product_notice", ""
                retry_at = time.time() + delay if delay else None
        timings = {"prompt_seconds": round(self.finished_at - self.prompt_at, 3)}
        if self.first_text_at is not None:
            timings["first_text_seconds"] = round(
                self.first_text_at - self.prompt_at, 3
            )
        changes = {}
        for tool in self.tools.values():
            if tool.status == "completed":
                changes.update(tool.diffs)
        return (
            state,
            {
                "summary": summary,
                "agy_status": reason,
                "commands": [],
                "timings": timings,
            },
            changes,
            code,
            action,
            retry_at,
        )
