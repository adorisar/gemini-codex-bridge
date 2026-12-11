"""Run Git in a private projection so it never reads live workspace paths."""

import errno
import os
import re
import selectors
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .domain import Fault, require
from .workspace_paths import (
    TreeScan,
    local_file_stat,
    open_at,
    opened,
    parts,
    read_bytes,
    relative_path,
)

GIT_BYTES = 256 * 1024 * 1024
WORKTREE_BYTES = 32 * 1024 * 1024
FILE_BYTES = 2 * 1024 * 1024
DIFF_BYTES = 48_000
STATUS_BYTES = 24_000
META_ENTRIES = 40_000


def repository(workspace, path, *, managed=False):
    names = parts(path)
    for length in range(len(names), -1, -1):
        root = "/".join(names[:length])
        try:
            with opened(workspace, "", root, directory=True, skip_dataless=True) as fd:
                info = os.stat(".git", dir_fd=fd, follow_symlinks=False)
        except (FileNotFoundError, Fault):
            continue
        require(
            stat.S_ISDIR(info.st_mode)
            or (managed and not root and stat.S_ISREG(info.st_mode)),
            "git_unavailable",
            "此路径使用外置或链接的 Git 元数据，请选择含有独立 .git 目录的仓库",
        )
        return root, "/".join(names[length:])
    raise Fault("git_unavailable", "此路径不在登记工作区内的 Git 仓库中")


class CopyBudget:
    def __init__(self, size):
        self.remaining = size
        self.deadline = time.monotonic() + 10

    def copy(self, fd, target, per_file):
        info = os.fstat(fd)
        if (
            info.st_size > min(per_file, self.remaining)
            or time.monotonic() >= self.deadline
        ):
            return False
        self.remaining -= info.st_size
        target.parent.mkdir(parents=True, exist_ok=True)
        with os.fdopen(os.dup(fd), "rb") as source, target.open("xb") as dest:
            left = info.st_size
            while left:
                if not (chunk := source.read(min(left, 1024 * 1024))):
                    raise Fault("git_changed", "文件在读取期间变动，请重试")
                dest.write(chunk)
                left -= len(chunk)
        require(
            os.fstat(fd).st_ctime_ns == info.st_ctime_ns,
            "git_changed",
            "文件在读取期间变动，请重试",
        )
        target.chmod(0o700 if info.st_mode & 0o111 else 0o600)
        return True


def metadata_member(parent, name):
    """Copy the index, refs and objects. Git config, hooks and alternates stay out."""
    if parent == "":
        return name in {
            "HEAD",
            "index",
            "packed-refs",
            "refs",
            "objects",
            "info",
        } or re.fullmatch(r"sharedindex\.[0-9a-f]{40,64}", name)
    if parent == "info":
        return name == "exclude"
    if parent == "objects":
        return name == "pack" or re.fullmatch(r"[0-9a-f]{2}", name)
    if parent == "objects/pack":
        return re.fullmatch(r"pack-[0-9a-f]{40,64}\.(pack|idx|rev)", name)
    if parent.startswith("objects/"):
        return re.fullmatch(r"[0-9a-f]{38}|[0-9a-f]{62}", name)
    return parent == "refs" or parent.startswith("refs/")


def copy_metadata(fd, shadow_git, checkout=None):
    scan = TreeScan(META_ENTRIES, seconds=10)
    budget = CopyBudget(GIT_BYTES)
    sha256 = False

    def visit(parent_fd, prefix, *, checkout_only=False):
        nonlocal sha256
        for name, info in scan.entries(parent_fd):
            if not metadata_member(prefix, name):
                continue
            if not prefix and checkout is not None:
                private = name in ("HEAD", "index") or name.startswith("sharedindex.")
                if private != checkout_only:
                    continue
            path = f"{prefix}/{name}" if prefix else name
            if relative_path(None, path) is None:
                continue
            if stat.S_ISDIR(info.st_mode):
                with open_at(
                    parent_fd, name, directory=True, skip_dataless=True
                ) as child:
                    visit(child, path)
                continue
            with open_at(parent_fd, name, skip_dataless=True) as source:
                require(
                    budget.copy(source, shadow_git / path, GIT_BYTES),
                    "git_limit",
                    "Git 对象库超过只读投影上限",
                )
            if prefix.startswith("objects/"):
                sha256 |= (
                    len(name) == 62
                    or len(name.removeprefix("pack-").split(".")[0]) == 64
                )

    visit(fd, "")
    if checkout is not None:
        visit(checkout, "", checkout_only=True)
    require(not scan.truncated, "git_limit", "Git 元数据过大，无法完成只读投影")
    require((shadow_git / "HEAD").is_file(), "git_unavailable", "Git HEAD 不可访问")
    (shadow_git / "refs").mkdir(exist_ok=True)
    (shadow_git / "objects").mkdir(exist_ok=True)
    (shadow_git / "config").write_text(
        "[core]\nrepositoryformatversion = 1\n[extensions]\nobjectFormat = sha256\n"
        if sha256
        else "[core]\nrepositoryformatversion = 0\n"
    )


def copy_worktree(workspace, root, scope, shadow):
    scan = TreeScan(12_000)
    budget = CopyBudget(WORKTREE_BYTES)
    copied = set()
    skip = False
    ignore_dirs = set()

    def ignore(directory, fd):
        nonlocal skip
        if directory in ignore_dirs:
            return
        ignore_dirs.add(directory)
        try:
            with open_at(fd, ".gitignore", skip_dataless=True) as source:
                budget.copy(source, shadow / directory / ".gitignore", FILE_BYTES)
        except Fault as exc:
            skip |= exc.code == "dataless"
        except OSError:
            pass

    def copy(path, fd):
        nonlocal skip
        if budget.copy(fd, shadow / path, FILE_BYTES):
            copied.add(path)
        else:
            skip = True

    names = parts(scope)
    for i in range(len(names)):
        parent = "/".join(names[:i])
        try:
            with opened(
                workspace, root, parent, directory=True, skip_dataless=True
            ) as fd:
                ignore(parent, fd)
        except Fault:
            break
    try:
        with opened(workspace, root, scope, directory=True, skip_dataless=True) as fd:
            ignore(scope, fd)
            for path, info in scan.walk(fd, scope):
                directory = stat.S_ISDIR(info.st_mode)
                try:
                    with opened(
                        workspace, root, path, directory=directory, skip_dataless=True
                    ) as source:
                        if directory:
                            ignore(path, source)
                        else:
                            copy(path, source)
                except Fault:
                    skip = True
    except Fault:
        if scope:
            try:
                with opened(
                    workspace, root, scope, directory=False, skip_dataless=True
                ) as source:
                    copy(scope, source)
            except Fault as exc:
                skip |= not missing(exc)
        else:
            raise
    return copied, scan.truncated or skip


def missing(exc):
    return getattr(exc.__cause__, "errno", None) == errno.ENOENT


def git(exe, shadow, args, cap, *, allow_missing_head=False):
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    deadline = time.monotonic() + 8
    cmd = [
        exe,
        "--no-pager",
        "--no-optional-locks",
        "--literal-pathspecs",
        "--git-dir=" + str(shadow / ".git"),
        "--work-tree=" + str(shadow),
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.bigFileThreshold=2097152",
        "-c",
        "core.attributesFile=" + os.devnull,
        "-c",
        "core.excludesFile=" + os.devnull,
        *args,
    ]
    with (
        subprocess.Popen(
            cmd, cwd=shadow, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        ) as process,
        selectors.DefaultSelector() as selector,
    ):
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            data = bytearray()
            while len(data) <= cap:
                require(
                    selector.select(max(0, deadline - time.monotonic())),
                    "timeout",
                    "Git 读取超时，请缩小文件范围",
                )
                chunk = os.read(
                    process.stdout.fileno(), min(65_536, cap + 1 - len(data))
                )
                if not chunk:
                    code = process.wait(timeout=1)
                    require(
                        code == 0 or (allow_missing_head and code == 128),
                        "git_unavailable",
                        "Git 元数据不完整或无法读取",
                    )
                    return bytes(data), False
                data.extend(chunk)
            return bytes(data[:cap]), True
        except subprocess.TimeoutExpired as exc:
            raise Fault("timeout", "Git 读取超时，请缩小文件范围") from exc
        finally:
            if process.poll() is None:
                process.kill()


def safe_status(workspace, root, copied, raw):
    for entry in raw.split(b"\0")[:-1]:
        path = relative_path(None, os.fsdecode(entry[3:]))
        if path is None:
            continue
        if path in copied:
            yield entry[:2].decode("ascii"), path
            continue
        # Paths omitted from the projection must not look like deletions.
        try:
            local_file_stat(workspace, root, path)
        except Fault as exc:
            if missing(exc):
                yield entry[:2].decode("ascii"), path


def regular_git_paths(exe, shadow, paths):
    allowed = {"100644", "100755"}
    for args, unborn in (
        (["ls-files", "--stage", "-z"], False),
        (["ls-tree", "-r", "-z", "HEAD"], True),
    ):
        raw, clipped = git(
            exe, shadow, [*args, "--", *paths], 262_144, allow_missing_head=unborn
        )
        require(not clipped, "git_limit", "暂存区过大，请缩小文件范围")
        for record in raw.split(b"\0")[:-1]:
            meta, _, path = record.partition(b"\t")
            if meta.split()[0].decode() not in allowed:
                yield os.fsdecode(path)


def copy_linked_metadata(workspace, repo, shadow_git):
    # The links must point both ways inside the repository registered by the bridge.
    with (
        opened(workspace, "", "", directory=True, skip_dataless=True) as worktree_fd,
        open_at(worktree_fd, ".git", skip_dataless=True) as pointer,
        opened(repo, "", "", directory=True, skip_dataless=True) as repo_fd,
        open_at(repo_fd, ".git", directory=True, skip_dataless=True) as common,
        open_at(common, "worktrees", directory=True, skip_dataless=True) as checkouts,
    ):
        raw = read_bytes(pointer, 8192).removesuffix(b"\n")
        git_dir = Path(os.fsdecode(raw.removeprefix(b"gitdir: ")))
        require(
            raw.startswith(b"gitdir: ")
            and git_dir.parent == repo / ".git" / "worktrees"
            and git_dir.name not in ("", ".", ".."),
            "git_unavailable",
            "任务的 worktree Git 元数据不匹配",
        )
        with (
            open_at(
                checkouts, git_dir.name, directory=True, skip_dataless=True
            ) as linked,
            open_at(linked, "gitdir", skip_dataless=True) as backlink,
        ):
            require(
                read_bytes(backlink, 8192).removesuffix(b"\n")
                == os.fsencode(workspace / ".git"),
                "git_unavailable",
                "任务的 worktree Git 元数据不匹配",
            )
            copy_metadata(common, shadow_git, checkout=linked)


@contextmanager
def projected_status(workspace, path, managed_repo):
    root, scope = repository(workspace, path, managed=managed_repo is not None)
    exe = shutil.which("git")
    require(exe, "config", "此设备没有可用的 Git")
    with tempfile.TemporaryDirectory(prefix="bridge-git-") as scratch:
        shadow = Path(scratch)
        try:
            if not root and managed_repo is not None:
                copy_linked_metadata(workspace, managed_repo, shadow / ".git")
            else:
                with (
                    opened(
                        workspace, "", root, directory=True, skip_dataless=True
                    ) as fd,
                    open_at(fd, ".git", directory=True, skip_dataless=True) as git_fd,
                ):
                    copy_metadata(git_fd, shadow / ".git")
            copied, truncated = copy_worktree(workspace, root, scope, shadow)
        except OSError as exc:
            raise Fault("git_unavailable", "无法安全地读取 Git 仓库") from exc
        raw, clipped = git(
            exe,
            shadow,
            [
                "status",
                "--short",
                "-z",
                "--no-renames",
                "--untracked-files=all",
                "--",
                *([scope] if scope else []),
            ],
            192_000,
        )
        truncated |= clipped
        yield exe, shadow, root, safe_status(workspace, root, copied, raw), truncated


def workspace_summary(workspace, managed_repo):
    with projected_status(workspace, "", managed_repo) as (
        exe,
        shadow,
        _,
        rows,
        truncated,
    ):
        with (shadow / ".git" / "HEAD").open("rb") as source:
            head = source.read(1024).decode(errors="replace").strip()
        commits, clipped = git(
            exe,
            shadow,
            ["log", "-5", "--format=%h %s", "--"],
            4096,
            allow_missing_head=True,
        )
        return {
            "branch": head.removeprefix("ref: refs/heads/")
            if head.startswith("ref: ")
            else "HEAD",
            "dirty_files": sum(1 for _ in rows),
            "commits": [
                line[:300] for line in commits.decode(errors="replace").splitlines()[:5]
            ],
            "truncated": truncated or clipped,
        }


def workspace_diff(workspace, path, *, managed_repo=None):
    with projected_status(workspace, path, managed_repo) as (
        exe,
        shadow,
        root,
        changes,
        truncated,
    ):
        rows = []
        length = 0
        for status, name in changes:
            length += len(os.fsencode(name)) + len(root.encode()) + 5
            if length > STATUS_BYTES or len(rows) >= 200:
                truncated = True
                break
            rows.append((status, name))
        paths = [name for status, name in rows if status != "??"]
        unsafe = set(regular_git_paths(exe, shadow, paths)) if paths else set()
        paths = [name for name in paths if name not in unsafe]
        patches = []
        remaining = DIFF_BYTES
        for flag in (["--cached"], []) if paths else ():
            patch, clipped = git(
                exe,
                shadow,
                [
                    "diff",
                    *flag,
                    "--no-renames",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--",
                    *paths,
                ],
                remaining,
            )
            patches.append(patch)
            remaining -= len(patch)
            truncated |= clipped
        diff = b"".join(patches).decode("utf-8", errors="replace").strip("\n")
        encoded = diff.encode()
        if len(encoded) > DIFF_BYTES:
            diff = encoded[:DIFF_BYTES].decode("utf-8", errors="ignore")
            truncated = True
        return {
            "repository": root,
            "status": "\n".join(
                f"{status} {root + '/' if root else ''}{name}"
                for status, name in rows
                if name not in unsafe
            ),
            "diff": diff,
            "truncated": truncated,
        }
