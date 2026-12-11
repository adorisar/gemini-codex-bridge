"""Compact, bounded overview using the same traversal rules as workspace reads."""

import json
import os
import re
import stat
import time
from contextlib import ExitStack

from .domain import Fault
from .workspace_check import allowed_argv
from .workspace_config import SKILL_ROOTS, load_project_config
from .workspace_edit import CREDENTIAL, workspace_root
from .workspace_git import workspace_summary
from .workspace_paths import TreeScan, local_file_stat, open_at, opened, read_bytes

DOCUMENTS = ("README.md", "AGENTS.md", "DESIGN.md", "package.json", "pyproject.toml")
RULES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md", ".cursorrules")


def rule_files(parent):
    rules = []
    for name in RULES:
        try:
            with open_at(parent, name, skip_dataless=True) as fd:
                size = os.fstat(fd).st_size
                preview = read_bytes(fd, 1204).decode("utf-8-sig", errors="replace")[
                    :300
                ]
            rules.append({"path": name, "bytes": size, "preview": preview})
        except (Fault, OSError):
            continue
    return rules


def skill_metadata(path, text):
    lines = text.splitlines()
    fields = {}
    if lines[:1] == ["---"] and "---" in lines[1:]:
        end = lines.index("---", 1)
        header, lines = lines[1:end], lines[end + 1 :]
        for i, line in enumerate(header):
            key, sep, value = line.partition(":")
            if sep and key in ("name", "description"):
                value = value.strip()
                block = []
                for continuation in header[i + 1 :]:
                    if continuation and not continuation[0].isspace():
                        break
                    block.append(continuation.strip())
                if value.rstrip("+-") in (">", "|"):
                    value = (" " if value.startswith(">") else "\n").join(block)
                else:
                    value = " ".join([value, *block]).strip()
                    if value.startswith('"'):
                        try:
                            value, _ = json.JSONDecoder().raw_decode(value)
                        except ValueError:
                            continue
                    elif value.startswith("'"):
                        quoted = re.match(r"'((?:''|[^'])*)'", value)
                        if not quoted:
                            continue
                        value = quoted[1].replace("''", "'")
                    else:
                        value = re.split(r"\s+#", value, maxsplit=1)[0]
                fields[key] = value.strip()
    summary = next(
        (line.strip().lstrip("#").strip() for line in lines if line.strip()), ""
    )
    return {
        "path": path,
        "name": (fields.get("name") or path.split("/")[-2])[:200],
        "description": (fields.get("description") or summary)[:200],
    }


def discover_skills(parent, extra_roots, keyword):
    scan = TreeScan(3000)
    skills, seen = [], set()
    needle = (keyword or "").casefold()

    def visit(fd, prefix, depth):
        for name, info in scan.entries(fd):
            if len(skills) == 40:
                return
            if CREDENTIAL.fullmatch(name):
                continue
            path = f"{prefix}/{name}"
            try:
                if stat.S_ISDIR(info.st_mode):
                    if depth < 3:
                        with open_at(
                            fd, name, directory=True, skip_dataless=True
                        ) as child:
                            visit(child, path, depth + 1)
                elif name == "SKILL.md" and path not in seen:
                    seen.add(path)
                    with open_at(fd, name, skip_dataless=True) as skill:
                        data = read_bytes(skill, 8192)
                    item = skill_metadata(
                        path, data.decode("utf-8-sig", errors="replace")
                    )
                    if any(needle in value.casefold() for value in item.values()):
                        skills.append(item)
            except (Fault, OSError):
                continue

    for path in dict.fromkeys((*SKILL_ROOTS, *extra_roots)):
        if len(skills) == 40 or not scan.remaining or time.monotonic() >= scan.deadline:
            break
        try:
            with ExitStack() as stack:
                fd = parent
                for name in path.split("/"):
                    fd = stack.enter_context(
                        open_at(fd, name, directory=True, skip_dataless=True)
                    )
                visit(fd, path, 0)
        except (Fault, OSError):
            continue
    return skills


def inspect_workspace(store, actor, workspace, task_id, max_depth, skill_keyword=None):
    with store.tx(False) as db:
        root = workspace_root(store, db, actor, workspace, task_id)
    depth = max(0, min(5, max_depth))
    scan = TreeScan(3000)
    tree = []

    def visit(fd, prefix, remaining):
        if not remaining:
            return
        for name, info in scan.entries(fd):
            if len(tree) >= 120:
                scan.truncated = True
                break
            path = prefix + name
            directory = stat.S_ISDIR(info.st_mode)
            tree.append(path + "/" if directory else path)
            if directory and remaining > 1:
                try:
                    with open_at(fd, name, directory=True, skip_dataless=True) as child:
                        visit(child, path + "/", remaining - 1)
                except (Fault, OSError):
                    scan.truncated = True

    with opened(root, "", "", directory=True, skip_dataless=True) as fd:
        config = load_project_config(fd)
        visit(fd, "", depth)
        rules = rule_files(fd)
        skills = discover_skills(fd, config.skill_roots, skill_keyword)
    checks = []
    for lane, command in config.lanes.items():
        try:
            allowed_argv(root, command, store.settings.check_commands)
        except Fault:
            continue
        checks.append({"lane": lane, "command": command})
    documents = []
    for name in DOCUMENTS:
        try:
            local_file_stat(root, "", name)
        except Fault:
            continue
        documents.append(name)
    try:
        git = workspace_summary(root, store.worktree_repository(root))
    except Fault as exc:
        git = {"error": exc.code, "detail": exc.action}
    return {
        "workspace": str(root),
        "tree": tree,
        "truncated": scan.truncated,
        "documents": documents,
        "git": git,
        "rules": rules,
        "skills": skills,
        "checks": checks,
        "config_file": config.config_file,
    }
