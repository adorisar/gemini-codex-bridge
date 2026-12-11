"""Classify ACP replies and the standalone Antigravity notices seen in practice."""

import math
import re

from .domain import Fault

ACTIONS = {
    "agy_auth": "请在本机交互式 Antigravity CLI 登录",
    "agy_service_disabled": "由本机所有者核对 Antigravity 账号状态",
    "agy_quota": "等 Antigravity 额度恢复后由用户决定是否继续",
    "agy_rate": "稍后核对 Antigravity 限流或容量状态",
    "agy_session": "请核对原 Antigravity 会话与本机账号",
    "agy_rpc_error": "检查 Antigravity 的本机 ACP 日志",
}
WAIT_ERRORS = {"agy_quota", "agy_rate"}
PRE_EXECUTION_CODES = {-32600, -32601, -32602, -32002}
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
AUTH_NOTICE = re.compile(
    r"Auth(?:entication)? required(?:[.;:]?\s*(?:Please\s+)?(?:run agy|sign in|log in)[^\n]*)?\.?",
    re.I,
)
DISABLED_NOTICE = re.compile(
    r"(?:This service|Gemini) has been disabled in this account for violation of Terms of Service\."
    r"\s*Please submit an appeal to continue using this product\.?(?:\s*Error ID:\s*[\w-]+)?",
    re.I,
)
QUOTA_TEXT = "Individual quota reached"
UPGRADE_TEXT = r"\.\s+Please upgrade your subscription to increase your limits\."
RESET_TEXT = r"(?:\s+Resets in\s+(?P<delay>(?:[0-9]{1,5}\s*[dhms]\s*){1,4})\.?)?"
RATE_NOTICE = re.compile(
    r"(?:Rate limit exceeded|Too many requests)\.?(?:\s+Please try again later\.?)?",
    re.I,
)


def delay_seconds(value):
    if type(value) in (int, float) and 0 < value <= 2**31:
        return math.ceil(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?s", value):
        return math.ceil(float(value[:-1])) or None
    return None


def reset_seconds(duration):
    parts = re.findall(r"([0-9]{1,5})\s*([dhms])", (duration or "").lower())
    if len(parts) != len({unit for _, unit in parts}):
        return None
    scale = {"d": 86400, "h": 3600, "m": 60, "s": 1}
    return sum(int(count) * scale[unit] for count, unit in parts) or None


def product_notice(text, *, structured=False):
    if not isinstance(text, str) or len(text) > 2500:
        return None, None
    text = ANSI.sub("", text).strip().lstrip("⚠️ \t\n")
    text = re.sub(r"(?i)^error:\s*", "", text)
    if structured:
        text = re.sub(
            r"(?i)^(?:permission_denied|resource_exhausted)(?:\s*\(code\s*(?:403|429)\))?\s*:\s*",
            "",
            text,
        )
        if text.casefold() in {"auth_required", "unauthenticated"}:
            return "agy_auth", None
    if DISABLED_NOTICE.fullmatch(text):
        return "agy_service_disabled", None
    if AUTH_NOTICE.fullmatch(text):
        return "agy_auth", None
    upgrade = rf"(?:{UPGRADE_TEXT}|\.?)" if structured else UPGRADE_TEXT
    if quota := re.fullmatch(QUOTA_TEXT + upgrade + RESET_TEXT, text, re.I):
        return "agy_quota", reset_seconds(quota["delay"])
    if RATE_NOTICE.fullmatch(text):
        return "agy_rate", None
    return None, None


def structured_error(error):
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    reasons = [data.get("reason"), data.get("status")]
    delay = delay_seconds(data.get("retryDelay"))
    quota = False
    details = data.get("details")
    if isinstance(details, list):
        for item in details[:32]:
            if not isinstance(item, dict):
                continue
            kind = item.get("@type")
            if kind == "type.googleapis.com/google.rpc.ErrorInfo":
                reasons.append(item.get("reason"))
            elif kind == "type.googleapis.com/google.rpc.QuotaFailure":
                quota = True
            elif kind == "type.googleapis.com/google.rpc.RetryInfo":
                delay = (
                    max(delay or 0, delay_seconds(item.get("retryDelay")) or 0) or None
                )
    for message in (data.get("short_error"), error.get("message"), data.get("message")):
        code, banner_delay = product_notice(message, structured=True)
        if code:
            retry = (
                (max(delay or 0, banner_delay or 0) or None)
                if code in WAIT_ERRORS
                else None
            )
            return code, retry
    tokens = {
        item.upper() for item in reasons if isinstance(item, str) and len(item) <= 100
    }
    if tokens & {"SERVICE_DISABLED", "ACCOUNT_DISABLED"}:
        return "agy_service_disabled", None
    if tokens & {"AUTH_REQUIRED", "UNAUTHENTICATED"} or error.get("code") == 401:
        return "agy_auth", None
    if quota or tokens & {
        "QUOTA_EXCEEDED",
        "QUOTA_EXHAUSTED",
        "RESOURCE_QUOTA_EXCEEDED",
        "INDIVIDUAL_QUOTA_REACHED",
    }:
        return "agy_quota", delay
    if (
        tokens
        & {
            "RATE_LIMIT_EXCEEDED",
            "RATELIMITEXCEEDED",
            "RESOURCE_EXHAUSTED",
            "MODEL_CAPACITY_EXHAUSTED",
        }
        or error.get("code") == 429
    ):
        return "agy_rate", delay
    return ("agy_session" if error.get("code") == -32002 else "agy_rpc_error"), None


class AgyRpcError(Fault):
    def __init__(self, method, error):
        self.rpc_method = method
        self.rpc_code = error["code"]
        code, self.retry_after = structured_error(error)
        super().__init__(code, ACTIONS[code])

    @property
    def rejected(self):
        # Some Antigravity builds reuse -32000 for several unrelated backend
        # failures. Only a recognized auth response proves this rejection.
        return self.rpc_code in PRE_EXECUTION_CODES or (
            self.rpc_code == -32000 and self.code == "agy_auth"
        )
