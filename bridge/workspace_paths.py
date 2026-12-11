"""Descriptor-relative traversal for all workspace contents exposed by the bridge."""

import os
import stat
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .domain import Fault, require

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
DATALESS_FLAG = getattr(
    stat, "SF_DATALESS", 0x40000000 if sys.platform == "darwin" else 0
)  # Darwin sys/stat.h on Python versions without SF_DATALESS.
EXCLUDED_NAMES = {
    "node_modules",
    "__pycache__",
    "venv",
    "site-packages",
}
EXCLUDED_SUFFIXES = {".key", ".pem", ".p12", ".pfx", ".jks"}


def allowed_name(name):
    return (
        bool(name)
        and not name.startswith(".")
        and name.isprintable()
        and "/" not in name
        and "\\" not in name
        and name.casefold() not in EXCLUDED_NAMES
        and Path(name).suffix.casefold() not in EXCLUDED_SUFFIXES
    )


def parts(path):
    names = path.split("/") if path else []
    require(
        len(path) <= 1024 and len(names) <= 48 and all(map(allowed_name, names)),
        "invalid",
        "请选择工作区内允许访问的相对路径",
    )
    return names


def relative_path(workspace, path, *, cwd=None):
    """Normalize a reported path without following aliases or accepting '..'."""
    if not isinstance(path, str) or not path:
        return None
    if cwd and not path.startswith("/"):
        path = str(Path(cwd)) + "/" + path
    if path.startswith("/"):
        if workspace is None:
            return None
        prefix = str(workspace).rstrip("/") + "/"
        if not path.startswith(prefix):
            return None
        path = path[len(prefix) :]
    try:
        return path if parts(path) else None
    except Fault:
        return None


def regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def is_dataless(info):
    return bool(getattr(info, "st_flags", 0) & DATALESS_FLAG)


def materialized_stat(parent, name):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    require(not is_dataless(info), "dataless", "云端文件或目录尚未下载")
    return info


@contextmanager
def open_at(parent, name, *, directory=False, skip_dataless=False):
    if skip_dataless:
        materialized_stat(parent, name)
    fd = os.open(name, DIR_FLAGS if directory else FILE_FLAGS, dir_fd=parent)
    try:
        if not directory:
            require(regular(os.fstat(fd)), "unavailable", "文件不可访问")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def opened(workspace, root, path, *, directory, skip_dataless=False):
    """Open a validated path under a workspace path or an already-open workspace fd."""
    names = parts(root) + parts(path)
    require(directory or path, "invalid", "请选择工作区文件")
    try:
        with ExitStack() as stack:
            if isinstance(workspace, int):
                fd = workspace
            else:
                workspace = Path(workspace)
                require(workspace.is_absolute(), "config", "登记工作区须为绝对路径")
                fd = stack.enter_context(
                    open_at(None, workspace.anchor, directory=True)
                )
                for name in workspace.parts[1:]:
                    fd = stack.enter_context(
                        open_at(fd, name, directory=True, skip_dataless=skip_dataless)
                    )
            for i, name in enumerate(names):
                fd = stack.enter_context(
                    open_at(
                        fd,
                        name,
                        directory=directory or i < len(names) - 1,
                        skip_dataless=skip_dataless,
                    )
                )
            yield fd
    except OSError as exc:
        raise Fault("unavailable", "工作区路径不可读，请刷新目录") from exc


def local_file_stat(workspace, root, path):
    names = parts(path)
    require(names, "invalid", "请选择工作区文件")
    with opened(
        workspace, root, "/".join(names[:-1]), directory=True, skip_dataless=True
    ) as fd:
        info = materialized_stat(fd, names[-1])
        require(regular(info), "unavailable", "文件不可访问")
        return info


def read_bytes(fd, limit):
    with os.fdopen(os.dup(fd), "rb") as source:
        return source.read(limit)


class TreeScan:
    """Bound a directory walk by entry count and time. Never visits linked directories."""

    def __init__(self, entry_limit, seconds=5):
        self.remaining = entry_limit
        self.deadline = time.monotonic() + seconds
        self.truncated = False

    def entries(self, fd):
        children = []
        with os.scandir(fd) as it:
            for child in it:
                if not self.remaining or time.monotonic() >= self.deadline:
                    self.truncated = True
                    break
                self.remaining -= 1
                if not allowed_name(child.name):
                    continue
                try:
                    info = child.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    self.truncated = True
                    continue
                if stat.S_ISDIR(info.st_mode) or regular(info):
                    children.append((child.name, info))
        return sorted(children, key=lambda entry: entry[0])

    def walk(self, fd, prefix=""):
        for name, info in self.entries(fd):
            path = f"{prefix}/{name}" if prefix else name
            directory = stat.S_ISDIR(info.st_mode)
            if relative_path(None, path) is None or (directory and is_dataless(info)):
                self.truncated = True
                continue
            yield path, info
            if directory:
                if not self.remaining or time.monotonic() >= self.deadline:
                    self.truncated = True
                    continue
                try:
                    with open_at(fd, name, directory=True, skip_dataless=True) as child:
                        yield from self.walk(child, path)
                except (OSError, Fault):
                    self.truncated = True
