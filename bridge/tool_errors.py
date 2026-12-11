"""MCP call failures use a stable, machine-readable envelope in error content."""

import functools
import inspect
import json
import sqlite3
from contextlib import contextmanager

from mcp.server.fastmcp.exceptions import ToolError

from .agy_acp import AgyDisconnected
from .codex import THREAD_LOCKED_ACTION, RpcError
from .domain import Fault


@contextmanager
def translate():
    try:
        yield
    except Fault as exc:
        code, action = exc.code, exc.action
        # Keep the existing wire value for memory errors.
        source = (
            "agy"
            if code.startswith("agy_")
            else "hikari"
            if code.startswith("memory")
            else "bridge"
        )
    except sqlite3.IntegrityError:
        code, action, source = "conflict", "刷新当前版本后重试", "storage"
    except sqlite3.DatabaseError:
        code, action, source = (
            "storage_unavailable",
            "检查存储空间和数据库，恢复后以原请求键核对",
            "storage",
        )
    except AgyDisconnected:
        code, action, source = (
            "executor_unavailable",
            "检查本机 Antigravity CLI 和 ACP 诊断",
            "agy",
        )
    except (ConnectionError, TimeoutError, RpcError, OSError) as exc:
        source = "codex"
        if isinstance(exc, RpcError) and exc.thread_locked:
            code, action = "thread_locked", THREAD_LOCKED_ACTION
        else:
            code, action = "executor_unavailable", "检查本机后端或原线程状态"
    else:
        return
    raise ToolError(
        json.dumps(
            {
                "code": code,
                "source": source,
                "next_action": action,
                "retry_owner": "caller",
            },
            ensure_ascii=False,
        )
    ) from None


def register(server, annotations, *, enabled=True):
    def decorate(fn):
        if not enabled:
            return fn
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def wrapped(*args, **kwargs):
                with translate():
                    return await fn(*args, **kwargs)
        else:

            @functools.wraps(fn)
            def wrapped(*args, **kwargs):
                with translate():
                    return fn(*args, **kwargs)

        return server.tool(annotations=annotations)(wrapped)

    return decorate
