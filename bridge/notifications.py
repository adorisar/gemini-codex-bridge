"""Deliver committed run events from a background task in the local worker."""

import asyncio
import json
import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .domain import RUN_NOTICE_STATES
from .task_sessions import codex_title

log = logging.getLogger(__name__)
LABELS = {
    "completed": "已完成",
    "failed": "执行失败",
    "waiting_input": "等待输入",
    "waiting_quota": "等待额度",
    "cancelled": "已取消",
}


@dataclass(frozen=True)
class RunNotice:
    seq: int
    run_id: str
    task_name: str
    state: str
    summary: str
    session_name: str = ""
    codex_title: str = ""
    source_chat: str = ""


def short_line(value, size):
    return " ".join(value.replace("\x00", "").split())[:size]


class MacOSNotifier:
    def __init__(self, settings):
        self.executable = settings.macos_notifier or (
            Path.home()
            / "Applications/Gemini Codex Bridge.app/Contents/MacOS/gemini-codex-bridge-app"
        )

    async def __call__(self, notice):
        subtitle = " · ".join(
            field
            for field in (
                f"Codex「{short_line(notice.codex_title, 55)}」"
                if notice.codex_title
                else "",
                f"← Gemini「{short_line(notice.source_chat, 45)}」"
                if notice.source_chat
                else "",
            )
            if field
        )
        body = f"run_id: {notice.run_id}\n{notice.summary}"
        if subtitle:
            # The native helper promotes this first line to a subtitle. Older helpers display it in the body.
            body = f"{subtitle}\n{body}"
        child = await asyncio.create_subprocess_exec(
            str(self.executable),
            "--notify-run",
            f"run-event-{notice.run_id}-{notice.seq}",
            f"{LABELS[notice.state]} · {short_line(notice.session_name or notice.task_name, 100)}",
            body,
            env={
                **os.environ,
                "GCB_NOTIFICATION_RUN_ID": notice.run_id
                if notice.state == "completed"
                else "",
            },
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(child.communicate(), 25)
        finally:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    child.kill()
                await child.communicate()
        if child.returncode:
            diagnostic = short_line(stderr.decode("utf-8", errors="replace"), 300)
            log.warning(
                "macOS notification %d exited with status %d%s",
                notice.seq,
                child.returncode,
                f": {diagnostic}" if diagnostic else "",
            )


class RunNotifications:
    def __init__(self, store, send):
        self.store = store
        self.send = send

    def claim(self):
        with self.store.tx(False) as db:
            cursor = db.execute(
                "SELECT seq FROM run_notification_cursor WHERE id=1"
            ).fetchone()
            if cursor is None:
                return None
            event = db.execute(
                """SELECT e.seq,e.run,e.kind,e.detail,t.name,t.session_name,t.source_chat,
                   r.report,r.action,r.thread,r.executor
                   FROM events e JOIN runs r ON r.id=e.run AND r.task=e.task
                   JOIN tasks t ON t.id=e.task
                   WHERE e.seq>? AND e.kind=r.state AND (
                       e.kind IN (?,?,?,?) OR
                       (e.kind='cancelled' AND r.delivery='desktop_queue' AND r.turn IS NOT NULL)
                   )
                   ORDER BY e.seq LIMIT 1""",
                (cursor[0], *RUN_NOTICE_STATES),
            ).fetchone()
        if event is None:
            return None
        # Claim before delivery. A failed send or restart must not repeat a banner.
        with self.store.tx() as db:
            claimed = db.execute(
                "UPDATE run_notification_cursor SET seq=? WHERE id=1 AND seq<?",
                (event["seq"], event["seq"]),
            ).rowcount
        if claimed:
            report = json.loads(event["report"] or "{}")
            summary = (
                report.get("summary")
                or event["action"]
                or event["detail"]
                or LABELS[event["kind"]]
            )
            return RunNotice(
                event["seq"],
                event["run"],
                short_line(event["name"], 100),
                event["kind"],
                short_line(summary, 180),
                event["session_name"],
                codex_title(event["thread"]) if event["executor"] == "codex" else "",
                event["source_chat"],
            )
        return None

    async def run(self):
        while True:
            try:
                notice = await asyncio.to_thread(self.claim)
                if notice:
                    await self.send(notice)
                    continue
            except Exception as exc:
                log.warning("Run notification unavailable: %s", type(exc).__name__)
            await asyncio.sleep(1)
