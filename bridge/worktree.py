"""Git operations for a task's linked checkout and its integration branch."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .domain import Fault, require

MergeStrategy = Literal["no-ff", "squash", "ff-only"]
LIVE_STATES = ("active", "conflict")
GIT_TIMEOUT = 30
OPERATIONS = (
    "MERGE_HEAD",
    "SQUASH_MSG",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "REBASE_HEAD",
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "BISECT_START",
)


def _git(cwd, *args, check=True, config=()):
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        result = subprocess.run(
            [
                "git",
                "--no-pager",
                "--no-optional-locks",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "rerere.enabled=false",
                "-c",
                "submodule.recurse=false",
                "-c",
                "gc.auto=0",
                "-c",
                "maintenance.auto=false",
                *(arg for setting in config for arg in ("-c", setting)),
                *args,
            ],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise Fault("git_timeout", f"Git {args[0]} 超时，请核对仓库状态") from exc
    except (OSError, ValueError) as exc:
        raise Fault("git_unavailable", f"无法在目标目录运行 Git {args[0]}") from exc
    if check and result.returncode:
        _failed(args[0], result)
    return result


def _failed(command, result):
    diagnostic = (result.stderr or result.stdout).decode(errors="replace").strip()
    raise Fault("git_failed", f"Git {command} 失败。{diagnostic[:1600]}")


def _branch(cwd):
    return (
        _git(cwd, "symbolic-ref", "--quiet", "HEAD", check=False)
        .stdout.decode(errors="replace")
        .rstrip("\n")
        .removeprefix("refs/heads/")
    )


def _ref(branch):
    return f"refs/heads/{branch}"


def _tip(cwd, ref):
    return _git(cwd, "rev-parse", "--verify", ref).stdout.decode("ascii").strip()


def _validate_repo(repo):
    require(canonical_directory(repo), "git_unavailable", "目标工作区目录不可用")
    result = _git(repo, "rev-parse", "--show-toplevel", check=False)
    require(
        result.returncode == 0
        and Path(os.fsdecode(result.stdout.removesuffix(b"\n"))) == repo
        and (repo / ".git").is_dir()
        and not (repo / ".git").is_symlink(),
        "git_unavailable",
        "目标工作区须为包含 .git 目录的 Git 主仓库根目录",
    )


def canonical_directory(path):
    try:
        return (
            path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()
        )
    except (OSError, RuntimeError, ValueError):
        return False


def _validate_branch(repo, branch):
    require(
        isinstance(branch, str)
        and bool(branch)
        and not branch.startswith("-")
        and "\0" not in branch
        and _git(repo, "check-ref-format", _ref(branch), check=False).returncode == 0,
        "invalid",
        "请提供有效的本地 Git 分支名",
    )


def _status(cwd, *, include_ignored=False):
    return _git(
        cwd,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=none",
        "--no-renames",
        *(("--ignored=matching",) if include_ignored else ()),
    ).stdout


def _dirty(cwd, *, include_ignored=False):
    return _status(cwd, include_ignored=include_ignored).count(b"\0")


def _dirty_paths(path, limit=10):
    if limit <= 0:
        return []
    entries = _status(path).split(b"\0", limit)
    return [entry[3:].decode(errors="replace") for entry in entries[:limit] if entry]


def _idle(git_dir):
    require(
        not any(os.path.lexists(git_dir / marker) for marker in OPERATIONS),
        "conflict",
        "请先完成或中止仓库正在进行的 Git 操作",
    )


def _ancestor(repo, tip, target):
    result = _git(repo, "merge-base", "--is-ancestor", tip, target, check=False)
    if result.returncode not in (0, 1):
        _failed("merge-base", result)
    return result.returncode == 0


def _worktrees(repo):
    output = _git(repo, "worktree", "list", "--porcelain", "-z").stdout
    for record in output.split(b"\0\0"):
        if record:
            yield dict(field.partition(b" ")[::2] for field in record.split(b"\0"))


@dataclass(frozen=True)
class Worktree:
    repo: Path
    path: Path
    branch: str
    base: str

    @classmethod
    def from_task(cls, row):
        return cls(
            Path(row["workspace"]),
            Path(row["worktree_path"]),
            row["worktree_branch"],
            row["worktree_base"],
        )

    def info(self, state):
        return {
            "path": str(self.path),
            "branch": self.branch,
            "base": self.base,
            "state": state,
        }


def task_worktree(row):
    if not row["worktree_path"]:
        return None
    return {
        **{
            field: row[f"worktree_{field}"]
            for field in ("path", "branch", "base", "state")
        },
        "exists": canonical_directory(Path(row["worktree_path"])),
    }


def checkout_path(repo, task_short_id):
    return repo.parent / ".gpt-worktrees" / repo.name / task_short_id


def _shared_node_modules_link(repo, checkout):
    source = repo / "node_modules"
    target = checkout / "node_modules"
    try:
        return target.is_symlink() and os.readlink(target) == str(source)
    except OSError:
        return False


def _link_shared_node_modules(repo, checkout):
    source = repo / "node_modules"
    target = checkout / "node_modules"
    if not source.is_dir() or source.is_symlink() or os.path.lexists(target):
        return
    if (
        _git(repo, "check-ignore", "-q", "--", "node_modules/", check=False).returncode
        != 0
    ):
        return
    # `.gitignore` typically has `node_modules/` (directory-only), which does not
    # match a symlink; add `/node_modules` to local `.git/info/exclude` so the
    # shared symlink is always ignored without touching tracked `.gitignore`.
    exclude = repo / ".git" / "info" / "exclude"
    try:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = (
            exclude.read_text(encoding="utf-8", errors="replace")
            if exclude.exists()
            else ""
        )
        if "/node_modules" not in existing.splitlines():
            sep = "" if (not existing or existing.endswith("\n")) else "\n"
            exclude.write_text(existing + sep + "/node_modules\n", encoding="utf-8")
        os.symlink(source, target)
    except OSError:
        return


def _has_other_ignored(tree):
    if not _dirty(tree.path, include_ignored=True):
        return False
    if not _shared_node_modules_link(tree.repo, tree.path):
        return True
    raw = _git(
        tree.path,
        "status",
        "--porcelain=v1",
        "-z",
        "--ignored=matching",
    ).stdout
    entries = [entry for entry in raw.split(b"\0") if entry]
    return any(entry != b"!! node_modules" for entry in entries)


def create_worktree(repo, task_short_id, *, base_branch=None, branch=None):
    _validate_repo(repo)
    base = _branch(repo) if base_branch is None else base_branch
    require(base, "invalid", "主仓库处于游离 HEAD，请指定基线分支")
    _validate_branch(repo, base)
    require(
        _git(
            repo, "show-ref", "--verify", "--quiet", _ref(base), check=False
        ).returncode
        == 0,
        "git_unavailable",
        "基线须为已有提交的本地分支",
    )
    branch = f"wt/{task_short_id}" if branch is None else branch
    _validate_branch(repo, branch)
    require(
        task_short_id not in ("", ".", "..")
        and Path(task_short_id).name == task_short_id,
        "invalid",
        "任务短 ID 无效",
    )
    path = checkout_path(repo, task_short_id)
    tree = Worktree(repo, path, branch, base)
    try:
        require(
            path.parent.resolve() == path.parent and not os.path.lexists(path),
            "conflict",
            "worktree 路径已占用或包含符号链接",
        )
        path.parent.mkdir(parents=True, exist_ok=True)
    except (OSError, RuntimeError) as exc:
        raise Fault("git_unavailable", "无法创建 worktree 的上级目录") from exc
    _git(
        repo,
        "worktree",
        "add",
        "--no-track",
        "-b",
        branch,
        "--",
        str(path),
        _ref(base),
        config=("worktree.useRelativePaths=false",),
    )
    _link_shared_node_modules(repo, path)
    return tree


def _checkout(tree, worktrees):
    row = next(
        (row for row in worktrees if row.get(b"worktree") == os.fsencode(tree.path)),
        None,
    )
    require(
        row and row.get(b"branch") == os.fsencode(_ref(tree.branch)),
        "workspace_mismatch",
        "worktree 目录或分支已变更，请先核对任务的 Git 工作区",
    )


def _live_checkout(tree):
    _validate_repo(tree.repo)
    require(
        canonical_directory(tree.path),
        "git_unavailable",
        "任务的 worktree 目录不可用",
    )
    _checkout(tree, _worktrees(tree.repo))
    actual = _git(tree.path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    require(
        Path(os.fsdecode(actual.stdout.removesuffix(b"\n"))) == tree.repo / ".git"
        and _branch(tree.path) == tree.branch,
        "workspace_mismatch",
        "worktree 的 Git 元数据与主仓库不一致",
    )


def worktree_status(tree, state):
    exists = canonical_directory(tree.path)
    result = {
        **tree.info(state),
        "exists": exists,
        "dirty_files": None,
        "ahead_commits": None,
    }
    if exists and state != "removed":
        _live_checkout(tree)
        tip = _tip(tree.repo, _ref(tree.branch))
        base = _tip(tree.repo, _ref(tree.base))
        result.update(
            dirty_files=_dirty(tree.path),
            ahead_commits=int(
                _git(tree.repo, "rev-list", "--count", f"{base}..{tip}").stdout
            ),
        )
    return result


def _rollback_merge(repo, before, strategy):
    require(
        _tip(repo, "HEAD") == before,
        "git_recovery_failed",
        "合并期间主线 HEAD 已变化，请在本机核对 Git 状态",
    )
    if strategy != "squash" and (repo / ".git" / "MERGE_HEAD").exists():
        _git(repo, "merge", "--abort")
    elif strategy == "squash" or _dirty(repo):
        _git(repo, "reset", "--merge", before)
        if strategy == "squash":
            (repo / ".git" / "SQUASH_MSG").unlink(missing_ok=True)
    require(
        _tip(repo, "HEAD") == before and _dirty(repo) == 0,
        "git_recovery_failed",
        "主线未恢复至合并前的干净状态，请在本机核对 Git 状态",
    )


def _validate_message(message):
    require(
        message is None
        or (isinstance(message, str) and bool(message.strip()) and "\0" not in message),
        "invalid",
        "提交信息无效",
    )


def _idle_checkout(tree):
    _live_checkout(tree)
    checkout_git = _git(tree.path, "rev-parse", "--absolute-git-dir").stdout
    _idle(Path(os.fsdecode(checkout_git.removesuffix(b"\n"))))
    _idle(tree.repo / ".git")


def _identity_config(path):
    config = []
    for key, fallback in (("user.name", "gptjimi"), ("user.email", "gptjimi@local")):
        value = _git(path, "config", "--get", key, check=False)
        if value.returncode not in (0, 1):
            _failed("config", value)
        if not value.stdout.strip():
            config.append(f"{key}={fallback}")
    return config


def commit_worktree(tree, message=None):
    _idle_checkout(tree)
    _validate_message(message)
    committed = bool(_dirty(tree.path))
    if committed:
        config = _identity_config(tree.path)
        _git(tree.path, "add", "-A")
        _git(
            tree.path,
            "commit",
            "-m",
            message or f"chore(worktree): save {tree.branch}",
            config=config,
        )
        require(not _dirty(tree.path), "conflict", "提交后 worktree 仍有未提交文件")
    return {
        "committed": committed,
        "commit": _tip(tree.repo, _ref(tree.branch)),
        "dirty_files": 0,
    }


def merge_worktree(
    tree, strategy="no-ff", cleanup=True, commit_message=None, auto_commit: bool = True
):
    require(strategy in ("no-ff", "squash", "ff-only"), "invalid", "合并策略无效")
    require(type(auto_commit) is bool, "invalid", "auto_commit 须为布尔值")
    _validate_message(commit_message)
    _idle_checkout(tree)
    repo = tree.repo
    auto_committed = False
    if _dirty(tree.path):
        require(auto_commit, "conflict", "worktree 有未提交文件，请先 commit")
        auto_committed = commit_worktree(tree, commit_message)["committed"]
    if paths := _dirty_paths(repo, 10):
        raise Fault(
            "conflict", f"主仓库有未提交文件，请先提交或暂存：{', '.join(paths)}"
        )
    require(
        _branch(repo) == tree.base,
        "conflict",
        f"主仓库当前须位于 {tree.base} 分支，请在本机切换后重试",
    )
    before = _tip(repo, "HEAD")
    tip = _tip(repo, _ref(tree.branch))
    try:
        args = [
            "merge",
            f"--{strategy}",
            "--no-edit",
            "--no-autostash",
            "--no-overwrite-ignore",
        ]
        if strategy == "no-ff":
            args.extend(
                ("--commit", "-m", commit_message or f"Merge branch '{tree.branch}'")
            )
        identity = _identity_config(repo) if strategy != "ff-only" else []
        _git(
            repo,
            *args,
            "--",
            tip,
            config=[f"branch.{tree.base}.mergeOptions=", *identity],
        )
        if strategy == "squash" and _dirty(repo):
            _git(
                repo,
                "commit",
                "-m",
                commit_message or f"Squash {tree.branch}",
                config=identity,
            )
    except Fault:
        try:
            # Capture paths while the conflicted index still exists, then restore it.
            conflicts = _git(
                repo, "diff", "--name-only", "--diff-filter=U", "-z"
            ).stdout
        finally:
            try:
                _rollback_merge(repo, before, strategy)
            except (Fault, OSError) as exc:
                raise Fault(
                    "git_recovery_failed", "自动恢复主线失败，请立即在本机核对 Git 状态"
                ) from exc
        if conflicts:
            return {
                **tree.info("conflict"),
                "auto_committed": auto_committed,
                "merge_commit": None,
                "conflict_files": conflicts.rstrip(b"\0")
                .decode(errors="replace")
                .split("\0"),
            }
        raise

    result = {
        **tree.info("merged"),
        "auto_committed": auto_committed,
        "merge_commit": _tip(repo, "HEAD"),
        "source_commit": tip,
        "cleaned_up": False,
    }
    return cleanup_merged_worktree(tree, result) if cleanup else result


def cleanup_merged_worktree(tree, result):
    result = dict(result)
    try:
        force = (
            result["state"] == "merged" and tree.path.exists() and not _dirty(tree.path)
        )
        remove_worktree(tree, force=force, merge=result)
    except Fault as exc:
        result["cleanup_error"] = {"code": exc.code, "message": exc.action}
    else:
        result.pop("cleanup_error", None)
        result["cleaned_up"] = True
    return result


def remove_worktree(tree, force=False, *, merge=None):
    _validate_repo(tree.repo)
    worktrees = list(_worktrees(tree.repo))
    registered = any(
        row.get(b"worktree") == os.fsencode(tree.path) for row in worktrees
    )
    exists = os.path.lexists(tree.path)
    if registered:
        _checkout(tree, worktrees)
    if exists:
        require(registered, "workspace_mismatch", "该目录已脱离任务的 Git worktree")
        _live_checkout(tree)
        # Forced post-merge cleanup may discard ignored files only.
        if not force or merge is not None:
            require(
                not _dirty(tree.path), "conflict", "worktree 有未提交文件，请先 commit"
            )
        if not force:
            require(
                not _has_other_ignored(tree),
                "conflict",
                "worktree 有 Git 忽略的文件，请移走后重试或明确使用 force 清理",
            )
    ref = _ref(tree.branch)
    result = _git(tree.repo, "rev-parse", "--verify", ref, check=False)
    tip = result.stdout.decode("ascii").strip() if result.returncode == 0 else None
    if tip and (not force or merge is not None):
        base = _tip(tree.repo, _ref(tree.base))
        require(
            _ancestor(tree.repo, tip, base)
            or (
                merge
                and tip == merge["source_commit"]
                and _ancestor(tree.repo, merge["merge_commit"], base)
            ),
            "conflict",
            "worktree 分支仍有未合并提交，请先合并或明确使用 force 清理",
        )
    if registered:
        if exists and _shared_node_modules_link(tree.repo, tree.path):
            (tree.path / "node_modules").unlink(missing_ok=True)
        options = ["--force"] if force else []
        _git(tree.repo, "worktree", "remove", *options, "--", str(tree.path))
    if tip:
        require(
            not any(
                row.get(b"branch") == os.fsencode(ref) for row in _worktrees(tree.repo)
            ),
            "conflict",
            "临时分支已在其他工作目录检出，请先核对",
        )
        _git(tree.repo, "update-ref", "-d", ref, tip)
    return tree.info("removed")
