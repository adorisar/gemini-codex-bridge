import fcntl
import os
import sqlite3
from pathlib import Path

from .domain import require
from .runs import Runs


def backup(store, target):
    target = Path(target)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.open("xb"):
        pass
    try:
        with store.tx(False) as db:
            dst = sqlite3.connect(target)
            try:
                db.backup(dst)
                require(
                    dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                    "storage",
                    "备份校验失败",
                )
            finally:
                dst.close()
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def resolve_stopped(store, run, evidence):
    require(len(evidence.strip()) >= 8, "invalid", "需要记录实际停止旧执行的证据")
    # An operator must stop the worker and verify the backend turn before giving up the lock.
    with (store.settings.state / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with store.tx() as db:
            row = db.execute(
                "SELECT * FROM runs WHERE id=? AND state='uncertain'", (run,)
            ).fetchone()
            require(row, "invalid", "仅能核销待核对的执行")
            Runs(store).finish(
                db,
                row,
                "cancelled",
                {"operator_verified_stopped": evidence},
                "verified_stopped",
                "检查工作区部分改动后决定是否继续",
            )


def backend(settings):
    # Refuse two backends on the same state. Keep lock open across exec.
    lock = (settings.state / "backend.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.set_inheritable(lock.fileno(), True)
    sock = settings.state / "codex.sock"
    if sock.exists():
        require(sock.is_socket(), "config", "套接字路径被文件占用")
        sock.unlink()
    cmd = [*settings.codex, "--listen", "unix://" + str(sock)]
    os.execvp(cmd[0], cmd)
