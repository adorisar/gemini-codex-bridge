"""Local operator input tied to a run and its live RPC connection."""

import json
import time

from .agy_acp import (
    MAX_PERMISSION_DETAILS,
    PERMISSION_CANCELLED,
    PERMISSION_REQUEST,
    binding_ref,
    permission_options,
)
from .domain import Fault, require
from .store import uid

PERMISSION_TIMEOUT = 300


def selected(option):
    return {"outcome": {"outcome": "selected", "optionId": option}}


class Interactions:
    def __init__(self, store):
        self.store = store

    def expire(self, session=None):
        with self.store.tx() as db:
            db.execute(
                """UPDATE questions SET state='expired' WHERE state IN ('open','ready','sending')
                   AND (? IS NULL OR session=?)""",
                (session, session),
            )

    def open(self, session, msg):
        """Record a Codex question, or defer it while its turn start is in flight."""
        if msg["method"] != "item/tool/requestUserInput":
            return False
        params = msg.get("params", {})
        questions = params.get("questions") or []
        if not questions:
            return False
        with self.store.tx() as db:
            r = db.execute(
                """SELECT id,task,state,intent,turn FROM runs WHERE thread=?
                            AND executor='codex' AND delivery='sandbox'
                            AND state IN ('dispatching','running','waiting_input','uncertain')""",
                (params.get("threadId"),),
            ).fetchone()
            if not r:
                return False
            if r["state"] == "dispatching":
                return None if r["intent"] in ("submitting", "accepted") else False
            if not r["turn"] or r["turn"] != params.get("turnId"):
                return False
            ident = uid()
            db.execute(
                "INSERT INTO questions(id,run,session,rpc,questions,state) VALUES(?,?,?,?,?,'open')",
                (ident, r["id"], session, json.dumps(msg["id"]), json.dumps(questions)),
            )
            db.execute(
                "UPDATE runs SET state='waiting_input',action=? WHERE id=?",
                ("由本机所有者答复问题 " + ident, r["id"]),
            )
            self.store.event(db, r["task"], r["id"], "waiting_input", ident)
        return True

    def open_permission(self, connection, run, message):
        params = message.get("params")
        if message.get("method") != PERMISSION_REQUEST or not isinstance(params, dict):
            return False
        session = params.get("sessionId")
        tool = params.get("toolCall")
        choices = permission_options(params.get("options"))
        if (
            not isinstance(session, str)
            or not isinstance(tool, dict)
            or not isinstance(tool.get("toolCallId"), str)
            or not choices
            or len(json.dumps(tool)) > MAX_PERMISSION_DETAILS
        ):
            return False
        rpc = json.dumps(message["id"])
        with self.store.tx() as db:
            row = db.execute(
                """SELECT task FROM runs WHERE id=? AND executor='agy' AND thread=? AND cancel=0
                   AND state IN ('running','waiting_input')""",
                (run, binding_ref(session)),
            ).fetchone()
            if not row:
                return False
            if db.execute(
                """SELECT 1 FROM questions WHERE session=? AND rpc=?
                   AND state IN ('open','ready','sending')""",
                (connection, rpc),
            ).fetchone():
                return True
            ident = uid()
            questions = [
                {
                    "id": "permission",
                    "question": "核对 Antigravity 请求的操作，选择本次许可的 optionId",
                    "tool_call": tool,
                    "options": list(choices.values()),
                }
            ]
            db.execute(
                """INSERT INTO questions(id,run,session,rpc,questions,state,kind,expires_at)
                   VALUES(?,?,?,?,?,'open','agy_permission',?)""",
                (
                    ident,
                    run,
                    connection,
                    rpc,
                    json.dumps(questions),
                    time.time() + PERMISSION_TIMEOUT,
                ),
            )
            db.execute(
                "UPDATE runs SET state='waiting_input',action=? WHERE id=?",
                ("本机所有者审批 Antigravity 权限 " + ident, run),
            )
            self.store.event(db, row["task"], run, "waiting_input", ident)
        return True

    def list(self):
        with self.store.tx(False) as db:
            return [
                {
                    "id": r["id"],
                    "run": r["run"],
                    "questions": json.loads(r["questions"]),
                    **(
                        {"kind": r["kind"], "expires_at": r["expires_at"]}
                        if r["kind"] == "agy_permission"
                        else {}
                    ),
                }
                for r in db.execute("SELECT * FROM questions WHERE state='open'")
            ]

    def answer(self, ident, answers):
        with self.store.tx() as db:
            q = db.execute(
                "SELECT * FROM questions WHERE id=? AND state='open'", (ident,)
            ).fetchone()
            require(q, "unavailable", "请求已结束或连接已更新")
            questions = json.loads(q["questions"])
            expected = {x["id"] for x in questions}
            require(
                isinstance(answers, dict)
                and set(answers) == expected
                and all(
                    isinstance(v, str) and v.strip() and len(v) <= 8000
                    for v in answers.values()
                ),
                "invalid",
                "按问题 ID 提供非空字符串回答",
            )
            if q["kind"] == "agy_permission":
                require(q["expires_at"] > time.time(), "unavailable", "权限请求已超时")
                require(
                    db.execute(
                        "SELECT 1 FROM runs WHERE id=? AND state='waiting_input' AND cancel=0",
                        (q["run"],),
                    ).fetchone(),
                    "unavailable",
                    "该 Antigravity 执行已停止等待审批",
                )
                require(
                    answers["permission"]
                    in {option["optionId"] for option in questions[0]["options"]},
                    "invalid",
                    "须选择该请求提供的单次 optionId",
                )
                result = selected(answers["permission"])
            else:
                result = {"answers": {k: {"answers": [v]} for k, v in answers.items()}}
            db.execute(
                "UPDATE questions SET state='ready',answer=? WHERE id=?",
                (json.dumps(result), ident),
            )

    def waiting(self, run):
        with self.store.tx(False) as db:
            return bool(
                db.execute(
                    """SELECT 1 FROM questions WHERE run=? AND
                                    state IN ('open','ready','sending')""",
                    (run,),
                ).fetchone()
            )

    async def deliver(self, api, session):
        with self.store.tx() as db:
            rows = db.execute(
                """SELECT q.* FROM questions q JOIN runs r ON q.run=r.id
                        WHERE q.session=? AND q.kind='codex_input' AND q.state='ready'
                        AND r.state='waiting_input' AND r.cancel=0""",
                (session,),
            ).fetchall()
            for q in rows:
                db.execute(
                    "UPDATE questions SET state='sending' WHERE id=?", (q["id"],)
                )
        for q in rows:
            await api.send(
                {"id": json.loads(q["rpc"]), "result": json.loads(q["answer"])}
            )
            with self.store.tx() as db:
                db.execute("UPDATE questions SET state='sent' WHERE id=?", (q["id"],))

    async def deliver_permissions(self, api, session):
        send = []
        with self.store.tx() as db:
            rows = db.execute(
                """SELECT q.*,r.cancel,r.task,r.state AS run_state FROM questions q
                   JOIN runs r ON q.run=r.id WHERE q.session=? AND q.kind='agy_permission'
                   AND q.state IN ('open','ready') AND r.state IN ('waiting_input','cancelling')""",
                (session,),
            ).fetchall()
            now = time.time()
            for row in rows:
                if row["cancel"] or row["run_state"] == "cancelling":
                    result, status = PERMISSION_CANCELLED, "expired"
                elif row["expires_at"] <= now:
                    options = json.loads(row["questions"])[0]["options"]
                    deny = next(
                        (
                            item["optionId"]
                            for item in options
                            if item["kind"] == "reject_once"
                        ),
                        None,
                    )
                    result, status = (
                        (selected(deny) if deny else PERMISSION_CANCELLED),
                        "expired",
                    )
                    self.store.event(
                        db, row["task"], row["run"], "permission_timed_out", row["id"]
                    )
                elif row["state"] == "ready":
                    result, status = json.loads(row["answer"]), "sent"
                else:
                    continue
                db.execute(
                    "UPDATE questions SET state='sending' WHERE id=?", (row["id"],)
                )
                send.append((row["id"], json.loads(row["rpc"]), result, status))
        for ident, rpc, result, status in send:
            delivered = await api.reply_permission(
                rpc,
                result,
                recheck=lambda: self.permission_current(ident, session),
            )
            with self.store.tx() as db:
                db.execute(
                    "UPDATE questions SET state=? WHERE id=? AND state='sending'",
                    (status if delivered else "expired", ident),
                )

    def permission_current(self, ident, session):
        with self.store.tx(False) as db:
            row = db.execute(
                """SELECT r.actor,r.task,r.private FROM questions q JOIN runs r ON r.id=q.run
                   WHERE q.id=? AND q.session=? AND q.kind='agy_permission' AND q.state='sending'
                   AND q.expires_at>? AND r.state='waiting_input' AND r.cancel=0""",
                (ident, session, time.time()),
            ).fetchone()
            if not row:
                return False
            try:
                self.store.task(db, row["actor"], row["task"], "execute")
                if row["private"]:
                    self.store.task(db, row["actor"], row["task"], "private_history")
            except Fault:
                return False
            return True
