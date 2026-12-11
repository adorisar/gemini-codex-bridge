"""Shared domain errors, authorization names and execution failure semantics."""

import hashlib
import json
from dataclasses import dataclass

OWNER = "local:owner"
DESKTOP_QUEUE = "desktop_queue"
DESKTOP_STOP_ACTION = "请在 Codex Desktop 停止该轮次，尚在排队时请从队列移除"
DESKTOP_CHECK_ACTION = "请在 Codex Desktop 打开目标会话，核对排队和轮次状态"
PERMISSIONS = {
    "read",
    "plan",
    "execute",
    "history",
    "private_history",
    "memory",
    DESKTOP_QUEUE,
}
FINISHED = {"completed", "failed", "cancelled"}
ACTIVE = ("dispatching", "running", "waiting_input", "cancelling", "uncertain")
RUN_NOTICE_STATES = ("completed", "failed", "waiting_input", "waiting_quota")


# Enforced by SQLite for every writer, including operator recovery and restarted workers.
TRANSITIONS = {
    "queued": {"dispatching", "cancelled"},
    "dispatching": {
        "queued",
        "waiting_quota",
        "waiting_memory",
        "running",
        "uncertain",
        "cancelled",
        "failed",
        "completed",
    },
    "waiting_quota": {"queued", "cancelled"},
    "waiting_memory": {"queued", "cancelled"},
    "running": {"waiting_input", "cancelling", "uncertain", *FINISHED},
    "waiting_input": {"running", "cancelling", "uncertain", *FINISHED},
    "cancelling": {"uncertain", *FINISHED},
    "uncertain": {"running", "waiting_input", "cancelling", *FINISHED},
}


class Fault(Exception):
    def __init__(self, code: str, action: str):
        self.code = code
        self.action = action
        super().__init__(f"{code}: {action}")


def require(condition, code, action):
    if not condition:
        raise Fault(code, action)


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class Failure:
    code: str
    action: str


def classify(error: dict) -> Failure:
    info = error.get("codexErrorInfo") or error.get("type")
    if isinstance(info, dict):
        info = next(iter(info), None)
    if not isinstance(info, str):
        info = None
    rules = {
        "modelProviderMismatch": ("binding_repair", "核对原执行提供方或由所有者换绑"),
        "threadNotFound": ("binding_repair", "核对原实例中的线程或由所有者换绑"),
        "usageLimitExceeded": ("quota", "恢复执行额度后继续"),
        "sessionBudgetExceeded": ("budget", "由所有者核对会话预算"),
        "contextWindowExceeded": ("context", "压缩上下文或确认换绑"),
        "rateLimitExceeded": ("rate", "退避后再试"),
        "serverOverloaded": ("rate", "稍后重试"),
        "unauthorized": ("auth", "在本机重新验证执行身份"),
        "sandboxError": ("permission", "核对允许的执行范围"),
        "badRequest": ("invalid", "修正请求后再派发"),
        "modelNotFound": ("model", "检查本机 Codex 模型配置"),
    }
    code, action = rules.get(info, ("upstream", "检查原轮次和执行器诊断"))
    return Failure(code, action)
