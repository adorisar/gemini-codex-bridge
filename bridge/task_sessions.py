"""Read task session metadata and resolve Codex titles from local desktop files."""

import json
import sqlite3
from contextlib import closing
from io import BufferedReader
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .domain import Fault, require
from .rollout import codex_home, open_rollout, thread_locations


class SessionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_name: str | None = None
    source_chat: str | None = None
    session_role: Literal["main", "subagent"] | None = None
    parent_task_id: str | None = None


def session_text(value):
    require(
        isinstance(value, str) and len(value) <= 160 and "\x00" not in value,
        "invalid",
        "会话名须在 160 字以内",
    )
    try:
        value.encode()
    except UnicodeError as exc:
        raise Fault("invalid", "会话名包含无效字符") from exc
    return " ".join(value.split())


def _title(value):
    if isinstance(value, str):
        value = " ".join(value.replace("\x00", "").split())[:160]
        return value.encode("utf-8", errors="replace").decode("utf-8")
    return ""


def codex_titles(threads):
    """Resolve a batch with one pass through the append-only index and one SQLite read."""
    wanted = {thread for thread in threads if thread}
    if not wanted:
        return {}
    titles = {}
    try:
        home = codex_home()
    except (OSError, RuntimeError, ValueError):
        return titles
    try:
        with (
            open_rollout(home / "session_index.jsonl") as raw,
            BufferedReader(raw) as index,
        ):
            for line in index:
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(record, dict):
                    continue
                thread, name = record.get("id"), record.get("thread_name")
                if (
                    isinstance(thread, str)
                    and thread in wanted
                    and isinstance(name, str)
                ):
                    titles[thread] = _title(name)
    except (OSError, ValueError, Fault):
        pass
    missing = [thread for thread in wanted if not titles.get(thread)]
    if missing:
        try:
            uri = (home / "state_5.sqlite").as_uri() + "?mode=ro&readonly_shm=1"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
                for thread in missing:
                    row = db.execute(
                        "SELECT title FROM threads WHERE id=?", (thread,)
                    ).fetchone()
                    if row:
                        titles[thread] = _title(row[0])
        except (sqlite3.Error, OSError, ValueError):
            pass
    return titles


def codex_title(thread_id):
    return codex_titles((thread_id,)).get(thread_id, "")


def resolve_task_workspace(store, db, workspace, codex_thread):
    if workspace:
        return workspace
    if codex_thread:
        try:
            cwd, _ = next(thread_locations(codex_thread), (None, None))
        except (OSError, Fault):
            cwd = None
        if root := store.match_workspace(cwd, db=db):
            return str(root)
    return str(store.settings.workspace)


SESSION_COLUMNS = "t.parent_task,t.session_role,t.session_name,t.source_chat"
TITLE_THREAD = """CASE WHEN b.executor='codex' AND (
    b.private=0 OR :local_owner OR EXISTS (
        SELECT 1 FROM grants g WHERE g.task=b.task AND g.actor=:actor
        AND g.permission='private_history'
    )
) THEN b.thread END AS title_thread"""


def session_fields(row, title):
    return {
        "parent_task_id": row["parent_task"],
        "session_role": row["session_role"],
        "session_name": row["session_name"],
        "source_chat": row["source_chat"],
        "codex_title": title,
    }
