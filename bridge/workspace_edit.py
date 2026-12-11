"""Owner-scoped workspace selection and atomic UTF-8 file changes."""

import os
import re
import secrets
import stat
from contextlib import ExitStack
from difflib import SequenceMatcher

from .domain import Fault, require
from .workspace_paths import open_at, opened, parts, read_bytes, regular
from .workspace_symbols import symbol_index
from .worktree import LIVE_STATES

FILE_LIMIT = 512 * 1024
CREDENTIAL = re.compile(
    r"^(?:id_(?:rsa|dsa|ecdsa|ed25519)(?:[._-].*)?|authorized_keys|known_hosts|"
    r"(?:credentials?|secrets?|client[-_]secret|service[-_]account|application_default_credentials)"
    r"(?:[._-].*)?|kubeconfig|auth\.json|token\.json|keychain(?:-db)?|"
    r".*\.mobileprovision)$",
    re.I,
)


def workspace_root(store, db, actor, workspace, task_id):
    require(
        store.settings.is_workspace_owner(actor), "unavailable", "仅工作区所有者可访问"
    )
    tree = ""
    if task_id is not None:
        task = store.task(db, actor, task_id)
        tree = task["worktree_path"]
        if tree and workspace in (None, "", tree):
            require(
                task["worktree_state"] in LIVE_STATES,
                "workspace_mismatch",
                "任务 worktree 已停用",
            )
        workspace = workspace or tree or task["workspace"] or None
    root = store.resolve_workspace_arg(workspace, db=db)
    managed = db.execute(
        "SELECT 1 FROM tasks WHERE worktree_path=? AND worktree_state IN (?,?)",
        (str(root), *LIVE_STATES),
    ).fetchone()
    require(
        not managed or str(root) == tree,
        "workspace_mismatch",
        "访问任务 worktree 时请指定对应任务",
    )
    return root


def encoded(content):
    try:
        data = content.encode("utf-8")
    except UnicodeError as exc:
        raise Fault("invalid", "需要有效的 UTF-8 文本") from exc
    require(len(data) <= FILE_LIMIT, "invalid", "单文件上限为 512 KiB")
    return data


def nearby(source, target, offset):
    lines = source.splitlines() or [""]
    if offset >= 0:
        index = source.count("\n", 0, offset)
    else:
        probe = max(
            target.splitlines() or [target], key=lambda line: len(line.strip())
        ).strip()[:160]
        matcher = SequenceMatcher(None, "", probe)
        best, index = -1, 0
        for i, line in enumerate(lines):
            matcher.set_seq1(line.strip()[:160])
            if matcher.real_quick_ratio() > best and matcher.quick_ratio() > best:
                score = matcher.ratio()
                if score > best:
                    best, index = score, i
                if best == 1:
                    break
    return "\n".join(
        f"{i + 1}: {lines[i][:300]}"
        for i in range(max(0, index - 2), min(len(lines), index + 3))
    )


def unique_offset(source, target, i):
    require(
        isinstance(target, str) and target, "invalid", f"替换块 {i} 需要非空匹配文本"
    )
    start = source.find(target)
    if start < 0 or source.find(target, start + 1) >= 0:
        reason = "未匹配" if start < 0 else "匹配不唯一"
        raise Fault(
            "edit_mismatch",
            f"替换块 {i} {reason}。原文件附近内容：\n{nearby(source, target, start)}",
        )
    return start


def anchor_span(source, edit, i):
    before, after = "anchor_before" in edit, "anchor_after" in edit
    if before:
        anchor = edit["anchor_before"]
        start = unique_offset(source, anchor, i) + len(anchor)
    if after:
        end = unique_offset(source, edit["anchor_after"], i)
    if before and after:
        require(
            edit.get("op", "replace") == "replace",
            "invalid",
            "Expected replace for paired anchors",
        )
        if start > end:
            raise Fault(
                "edit_mismatch",
                f"Anchors overlap or are reversed:\n{nearby(source, anchor, start)}",
            )
        return start, end
    if before and edit.get("op") == "insert_after":
        return start, start
    if after and edit.get("op") == "insert_before":
        return end, end
    raise Fault("invalid", "A single anchor requires its matching insertion operation")


def symbol_span(source, symbols, edit, replacement):
    name = edit["symbol"]
    require(isinstance(name, str) and name, "invalid", "Expected a symbol name")
    matches = [
        (s, e) for n, s, e in symbols if n == name or n.rsplit(".", 1)[-1] == name
    ]
    if len(matches) != 1:
        names = list(dict.fromkeys(n for n, _, _ in symbols))[:20]
        raise Fault(
            "edit_mismatch",
            f"Expected one definition of {name}. Symbols: {', '.join(names)}",
        )
    start, end = matches[0]
    op = edit.get("op", "replace")
    if op == "delete":
        return start, end, ""
    require(
        op in ("replace", "insert_before", "insert_after"),
        "invalid",
        "Unknown symbol operation",
    )
    # A symbol occupying whole lines retains the line boundary when the caller
    # supplies a replacement or insertion without a final newline.
    if op == "insert_before":
        end = start
    elif op == "insert_after":
        start = end
    if replacement:
        newline = "\r\n" if "\r\n" in source else "\n"
        if (
            op == "insert_after"
            and start == len(source)
            and not source.endswith(("\n", "\r"))
        ):
            if not replacement.startswith(("\n", "\r")):
                replacement = newline + replacement
        elif (end == 0 or source[end - 1] in "\r\n") and not replacement.endswith(
            ("\n", "\r")
        ):
            replacement += newline
    return start, end, replacement


def apply_edits(source, edits, path=""):
    require(
        isinstance(edits, list) and 0 < len(edits) <= 128,
        "invalid",
        "每次需要 1 到 128 个替换块",
    )
    spans = []
    symbols = None
    for i, edit in enumerate(edits, 1):
        require(isinstance(edit, dict), "invalid", f"替换块 {i} 需要对象")
        anchored = "anchor_before" in edit or "anchor_after" in edit
        require(
            sum(("target" in edit, "symbol" in edit, anchored)) == 1,
            "invalid",
            "Choose a target, symbol or anchor edit",
        )
        replacement = edit.get(
            "replacement",
            "" if edit.get("op") == "delete" and "symbol" in edit else None,
        )
        require(
            isinstance(replacement, str),
            "invalid",
            f"替换块 {i} 需要非空 target 和文本 replacement",
        )
        if "symbol" in edit:
            if symbols is None:
                symbols = symbol_index(source, path)
            spans.append(symbol_span(source, symbols, edit, replacement))
        else:
            if anchored:
                start, end = anchor_span(source, edit, i)
            else:
                target = edit["target"]
                start = unique_offset(source, target, i)
                end = start + len(target)
            spans.append((start, end, replacement))
    cursor, pieces = 0, []
    for start, end, replacement in sorted(spans, key=lambda span: span[:2]):
        require(start >= cursor, "edit_overlap", "替换块在原文件中重叠")
        pieces.extend((source[cursor:start], replacement))
        cursor = end
    return "".join([*pieces, source[cursor:]])


def change_file(
    store, actor, path, workspace, task_id, *, content=None, edits=None, overwrite=False
):
    names = parts(path)
    require(
        names and not any(CREDENTIAL.fullmatch(name) for name in names),
        "invalid",
        "请选择普通工作区文件，凭据路径不可写",
    )
    # Serialize bridge edits and local mode changes through publication.
    with store.tx() as db:
        root = workspace_root(store, db, actor, workspace, task_id)
        store.require_writable_workspace(root / path, db=db)
        data = encoded(content) if edits is None else None
        with (
            opened(root, "", "", directory=True, skip_dataless=True) as parent,
            ExitStack() as stack,
        ):
            for name in names[:-1]:
                if data is not None:
                    try:
                        os.mkdir(name, 0o755, dir_fd=parent)
                    except FileExistsError:
                        pass
                parent = stack.enter_context(
                    open_at(parent, name, directory=True, skip_dataless=True)
                )
            leaf = names[-1]
            try:
                info = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info:
                require(regular(info), "invalid", "链接和特殊文件不可写")
                require(overwrite or edits is not None, "conflict", "文件已存在")
            if edits is not None:
                require(info, "unavailable", "文件不存在")
                with open_at(parent, leaf, skip_dataless=True) as fd:
                    raw = read_bytes(fd, FILE_LIMIT + 1)
                require(len(raw) <= FILE_LIMIT, "invalid", "单文件上限为 512 KiB")
                try:
                    source = raw.decode("utf-8")
                except UnicodeError as exc:
                    raise Fault("invalid", "请选择 UTF-8 文本文件") from exc
                data = encoded(apply_edits(source, edits, path))
            temp = ".bridge-" + secrets.token_hex(16)
            fd = os.open(
                temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent
            )
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(data)
                    output.flush()
                    if info:
                        os.fchmod(output.fileno(), stat.S_IMODE(info.st_mode) & 0o777)
                    os.fsync(output.fileno())
                if info is None:
                    try:
                        os.link(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
                    except FileExistsError as exc:
                        raise Fault("conflict", "文件已存在") from exc
                else:
                    current = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                    require(
                        os.path.samestat(info, current)
                        and info.st_ctime_ns == current.st_ctime_ns,
                        "conflict",
                        "文件已变更，请重新核对",
                    )
                    os.replace(temp, leaf, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                try:
                    os.unlink(temp, dir_fd=parent)
                except FileNotFoundError:
                    pass
    return {"workspace": str(root), "path": path, "bytes": len(data)}
