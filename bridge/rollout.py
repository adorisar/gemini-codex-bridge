"""Bounded, read-only projections of Codex JSONL rollouts."""

import json
import os
import sqlite3
import stat
import time
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from itertools import chain
from pathlib import Path
from uuid import UUID

from .domain import require

BLOCK_BYTES = 256 * 1024
TAIL_BYTES = 16 * 1024 * 1024
RECORD_BYTES = 512 * 1024
TEXT_BYTES = 20_000
START = {"task_started", "turn_started"}
END = {
    "task_complete": "completed",
    "turn_complete": "completed",
    "turn_aborted": "interrupted",
}


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute()


@contextmanager
def open_rollout(path):
    # Refuse non-regular paths without blocking on a FIFO.
    require(Path(path).suffix == ".jsonl", "invalid_rollout", "Codex 历史路径无效")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb", buffering=0) as handle:
        require(
            stat.S_ISREG(os.fstat(handle.fileno()).st_mode),
            "invalid_rollout",
            "Codex 历史路径不是普通文件",
        )
        yield handle


def decode(line):
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None, {}
    if (
        isinstance(value, dict)
        and isinstance(payload := value.get("payload"), dict)
        and (payload.get("type") is None or isinstance(payload["type"], str))
    ):
        return value.get("type"), payload
    return None, {}


def candidates(home, thread):
    try:
        ident = UUID(thread)
    except ValueError:
        return
    if str(ident) != thread:
        return
    pattern = f"rollout-*-{thread}.jsonl"
    if ident.version == 7:
        # The filename date uses the host's local clock. Fall back to the tree
        # for imported, archived, or moved sessions.
        epoch = (ident.int >> 80) / 1000
        try:
            day = datetime.fromtimestamp(epoch, timezone.utc).astimezone()
            yield from (home / "sessions" / day.strftime("%Y/%m/%d")).glob(pattern)
        except (OSError, OverflowError, ValueError):
            pass
    yield from (home / "archived_sessions").glob(pattern)
    yield from (home / "sessions").glob(f"*/*/*/{pattern}")


def indexed_locations(home, thread):
    for path in sorted(home.glob("state_*.sqlite"), reverse=True):
        try:
            with closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.05)
            ) as db:
                row = db.execute(
                    "SELECT cwd,rollout_path FROM threads WHERE id=?", (thread,)
                ).fetchone()
        except sqlite3.Error:
            continue
        if row:
            yield row


def _session_file_size(home, path):
    if path.suffix != ".jsonl":
        return None
    resolved = path.resolve()
    if not any(
        resolved.is_relative_to(home / root)
        for root in ("sessions", "archived_sessions")
    ):
        return None
    info = os.stat(path, follow_symlinks=False)
    return info.st_size if stat.S_ISREG(info.st_mode) else None


@lru_cache(maxsize=512)
def _size_path(home, thread, period):
    # Cache location discovery across panel polls, including misses. Recheck moved
    # sessions periodically and always measure the current size of a known file.
    hints = (
        Path(hint)
        for _, hint in indexed_locations(home, thread)
        if isinstance(hint, str) and hint
    )
    for path in chain(hints, candidates(home, thread)):
        try:
            if _session_file_size(home, path) is not None:
                return path
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def rollout_size(thread):
    """Measure a regular session file without opening or parsing its contents."""
    try:
        home = codex_home().resolve()
        path = _size_path(home, thread, int(time.monotonic() // 15))
        return _session_file_size(home, path) if path else None
    except (OSError, ValueError, RuntimeError):
        return None


def thread_locations(thread):
    home = codex_home()
    yield from indexed_locations(home, thread)
    for path in candidates(home, thread):
        try:
            with open_rollout(path) as handle:
                kind, meta = decode(handle.readline(RECORD_BYTES + 1))
        except FileNotFoundError:
            continue
        if kind == "session_meta" and thread in (
            meta.get("id"),
            meta.get("session_id"),
        ):
            yield meta.get("cwd"), path


def find_rollout(thread, validate, hint=None):
    if hint:
        try:
            with open_rollout(hint):
                return Path(hint)
        except FileNotFoundError:
            pass
    for cwd, path in thread_locations(thread):
        validate(cwd)
        if path and Path(path).is_file():
            return Path(path)
    return None


class ReverseRecords:
    """Yield complete lines and their exclusive byte ends within one read budget."""

    def __init__(self, handle, end):
        self.handle = handle
        self.offset = end
        self.floor = max(0, end - TAIL_BYTES)
        self.omitted = False

    def __iter__(self):
        block = BLOCK_BYTES
        suffix = b""
        end = self.offset
        length = 0
        while self.offset > self.floor:
            size = min(block, self.offset - self.floor)
            self.offset -= size
            self.handle.seek(self.offset)
            data = self.handle.read(size)
            parts = data.split(b"\n")
            for index in range(len(parts) - 1, -1, -1):
                part = parts[index]
                length += len(part)
                if length <= RECORD_BYTES:
                    suffix = part + suffix
                if index:
                    if length > RECORD_BYTES:
                        self.omitted = True
                    elif suffix:
                        yield end, suffix
                    end -= length + 1
                    suffix = b""
                    length = 0
            block = min(block * 2, 2 * 1024 * 1024)
        if self.floor == 0:
            if length > RECORD_BYTES:
                self.omitted = True
            elif suffix:
                yield end, suffix


def text_content(content):
    if isinstance(content, str):
        return content[:TEXT_BYTES]
    if not isinstance(content, list):
        return ""
    return "\n".join(
        part["text"][:TEXT_BYTES]
        for part in content[:16]
        if isinstance(part, dict)
        and part.get("type") in ("text", "Text", "input_text", "output_text")
        and isinstance(part.get("text"), str)
    )[:TEXT_BYTES]


def message(role, text, client_id=None):
    if role == "user":
        return {
            "type": "userMessage",
            "content": [{"type": "text", "text": text}],
            "clientId": client_id,
        }
    return {"type": "agentMessage", "text": text}


def file_changes(changes):
    if isinstance(changes, dict):
        changes = [
            {"path": path, "kind": kind} for path, kind in list(changes.items())[:200]
        ]
    return {
        "type": "fileChange",
        "changes": [
            {
                "path": entry["path"],
                "kind": {
                    "type": kind.get("type"),
                    "move_path": kind.get("move_path", kind.get("movePath")),
                },
            }
            for entry in (changes[:200] if isinstance(changes, list) else [])
            if isinstance(entry, dict)
            and isinstance(entry.get("path"), str)
            and isinstance(kind := entry.get("kind"), dict)
        ],
    }


def project_item(kind, payload):
    event = payload.get("type")
    if kind == "response_item" and event == "message":
        role = payload.get("role")
        if role in ("user", "assistant") and (
            text := text_content(payload.get("content"))
        ):
            return message(role, text)
    if kind != "event_msg":
        return None
    if event in ("user_message", "agent_message"):
        role = "user" if event == "user_message" else "assistant"
        return message(
            role, text_content(payload.get("message")), payload.get("client_id")
        )
    if event == "patch_apply_end" and payload.get("success"):
        return file_changes(payload.get("changes"))
    item = payload.get("item")
    if event != "item_completed" or not isinstance(item, dict):
        return None
    match item.get("type"):
        case "UserMessage" | "AgentMessage":
            role = "user" if item["type"] == "UserMessage" else "assistant"
            return message(
                role, text_content(item.get("content")), item.get("client_id")
            )
        case "FileChange":
            return file_changes(item.get("changes"))
        case "CommandExecution":
            return {
                "type": "commandExecution",
                "command": text_content(item.get("command"))[:1000],
                "status": item.get("status"),
                "exitCode": item.get("exit_code"),
            }
    return None


class Turn:
    def __init__(self):
        self.id = None
        self.status = "inProgress"
        self.terminal = False
        self.started = False
        self.summary = ""
        self.error = None
        self.items = deque()
        self.seen_text = set()
        self.marker = False
        self.truncated = False

    def record(self, kind, payload, run):
        event = payload.get("type")
        if kind == "event_msg":
            if event in END and (not self.terminal or event == "turn_aborted"):
                self.status = END[event]
                self.terminal = True
                self.summary = (
                    text_content(payload.get("last_agent_message")) or self.summary
                )
                if self.status == "completed" and isinstance(
                    error := payload.get("error"), dict
                ):
                    self.status = "failed"
                    detail = error.get("codexErrorInfo", error.get("codex_error_info"))
                    if isinstance(detail, dict):
                        detail = next(iter(detail), None)
                    self.error = {
                        "codexErrorInfo": text_content(detail),
                        "message": text_content(error.get("message"))[:4000],
                    }
            if event in START:
                self.started = True
        item = project_item(kind, payload)
        if not item:
            return
        if item["type"] in ("agentMessage", "userMessage"):
            text = item.get("text") or item.get("content", [{}])[0].get("text")
            if run and item["type"] == "userMessage":
                marker = f"[bridge-run {run}]"
                self.marker |= item.get("clientId") == run or bool(
                    text and (text == marker or text.startswith(marker + "\n"))
                )
            key = (item["type"], text)
            if key in self.seen_text:
                return
            if len(self.items) < 64:
                self.seen_text.add(key)
        if len(self.items) < 64:
            self.items.appendleft(item)
        else:
            self.truncated = True

    def view(self, omitted):
        items = list(self.items)
        last_message = next(
            (
                item["text"]
                for item in reversed(items)
                if item["type"] == "agentMessage"
            ),
            "",
        )
        if self.summary and self.summary != last_message:
            items.append(message("assistant", self.summary))
        return {
            "id": self.id,
            "status": self.status,
            "items": items,
            "error": self.error,
            "truncated": omitted or self.truncated or not self.started,
            "rollout_terminal": self.terminal,
        }


def read_tail(
    path, *, cursor=None, limit=1, turn_id=None, run=None, after_turn=None, allowed=None
):
    with open_rollout(path) as handle:
        info = os.fstat(handle.fileno())
        end = info.st_size
        skip_id, rollback = None, 0
        if cursor is not None:
            device, inode, end, skip_id, rollback = cursor
            require(
                (device, inode) == (info.st_dev, info.st_ino)
                and 0 < end <= info.st_size,
                "invalid_cursor",
                "Codex 历史文件已变更，请从最新轮次重新读取",
            )
        scan = ReverseRecords(handle, end)
        turns = []
        current = Turn()
        next_end = None
        anchor = False
        line_end = end
        skip_next = None

        def collect(incomplete=False):
            if not current.id or current.id == skip_id:
                return
            if turn_id and current.id != turn_id:
                return
            if run and not current.marker:
                return
            if allowed is not None and current.id not in allowed:
                return
            turns.append(current.view(incomplete or scan.omitted))

        for line_end, line in scan:
            kind, payload = decode(line)
            event = payload.get("type")
            ident = (
                payload.get("turn_id")
                if kind in ("event_msg", "turn_context")
                else None
            )
            if not isinstance(ident, str) or not ident:
                ident = None
            rewind = kind == "event_msg" and event == "thread_rolled_back"
            if rewind or (ident and current.id and ident != current.id):
                if not rollback:
                    collect()
                elif current.id:
                    rollback -= 1
                if len(turns) >= limit:
                    next_end = line_end
                    break
                if current.id and current.id == skip_id:
                    skip_id = None
                current = Turn()
            if rewind:
                count = payload.get("num_turns")
                if type(count) is int and count > 0:
                    rollback += count
                continue
            if ident:
                if ident == after_turn and not rollback:
                    anchor = True
                    break
                current.id = ident
            current.record(kind, payload, run)
        else:
            if not rollback:
                before = len(turns)
                collect(incomplete=scan.floor > 0)
                if len(turns) > before:
                    skip_next = current.id
            if scan.floor > 0 and not (turn_id and turns):
                # Include the boundary again so the older page starts on a full line.
                next_end = line_end if line_end < end else scan.floor
                skip_next = skip_next or skip_id

        return {
            "data": turns,
            "nextCursor": [info.st_dev, info.st_ino, next_end, skip_next, rollback]
            if next_end
            else None,
            "truncated": bool(
                scan.omitted
                or scan.floor > 0
                and next_end
                and len(turns) < limit
                or any(turn["truncated"] for turn in turns)
            ),
            "anchor": anchor,
        }
