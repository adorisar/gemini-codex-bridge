"""Index materialized outputs without requiring a plan's attachment manifest."""

import json
import stat
import time
import zlib
from pathlib import Path

from .domain import Fault, require
from .result_files import CODE, kind
from .workspace_paths import TreeScan, local_file_stat, opened, relative_path

MAX_FILES = 200
SCAN_ENTRIES = 150_000
SCAN_SECONDS = 10


def fingerprint(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def snapshot(workspace):
    started_ns = time.time_ns()
    scan = TreeScan(SCAN_ENTRIES, SCAN_SECONDS)
    files = {}
    try:
        with opened(workspace, "", "", directory=True, skip_dataless=True) as fd:
            for path, info in scan.walk(fd):
                if stat.S_ISREG(info.st_mode):
                    files[path] = fingerprint(info)
    except Fault:
        scan.truncated = True
    return {"files": files, "truncated": scan.truncated, "started_ns": started_ns}


def capture_baseline(workspace):
    data = json.dumps(
        {**snapshot(workspace), "workspace": str(workspace)},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    return zlib.compress(data, level=1)


def reported_changes(workspace, turn, *, cwd=None):
    changes = {}
    for item in turn.get("items", []):
        if item["type"] != "fileChange":
            continue
        for change in item.get("changes", []):
            detail = change.get("kind") or {}
            path = relative_path(workspace, change.get("path"), cwd=cwd)
            if path:
                changes[path] = (
                    "delete" if detail.get("move_path") else detail.get("type")
                )
            if moved := relative_path(workspace, detail.get("move_path"), cwd=cwd):
                changes[moved] = "add"
    return changes


def category(path):
    if Path(path).suffix.lower() in CODE or Path(path).name.lower() in {
        "dockerfile",
        "makefile",
        "rakefile",
        "gemfile",
    }:
        return "code"
    return {
        "image": "image",
        "animation": "video",
        "text": "document",
        "pdf": "document",
    }.get(kind(path), "other")


def collect(
    workspace,
    baseline,
    reported,
    *,
    include_workspace=True,
    identities=None,
    executor="codex",
    legacy_workspace=None,
):
    before = json.loads(zlib.decompress(baseline)) if baseline else None
    if before is not None:
        require(
            before.get("workspace", str(workspace)) == str(workspace),
            "workspace_mismatch",
            "执行的工作区登记已变更，请核对原执行",
        )
        if "workspace" not in before and legacy_workspace not in (None, workspace):
            # Baselines written before multi-workspace support were always primary.
            before = None
    after = snapshot(workspace) if include_workspace and before is not None else None
    changed = {}
    if after is not None:
        for path, info in after["files"].items():
            old = before["files"].get(path)
            if old is not None and old != info:
                changed[path] = "modified"
            elif old is None and not before["truncated"]:
                changed[path] = "added"
            elif old is None and info[-1] >= before["started_ns"]:
                # The baseline didn't reach this path. The later ctime is still
                # evidence of a change, but doesn't establish whether it is new.
                changed[path] = "changed"

    # Check explicit paths even when the directory scan hit a limit.
    files = []
    omitted_placeholder = False
    for path in dict.fromkeys([*reported, *changed]):
        if path not in changed and reported[path] == "delete":
            continue
        if len(files) == MAX_FILES:
            break
        try:
            info = local_file_stat(workspace, "", path)
        except Fault as exc:
            omitted_placeholder |= exc.code == "dataless"
            continue
        if before is not None and (executor == "agy" or not include_workspace):
            prior = before["files"].get(path)
            current = fingerprint(info)
            unchanged = prior == current or (
                prior is None
                and before["truncated"]
                and info.st_ctime_ns < before["started_ns"]
            )
            if unchanged and executor == "agy":
                # ACP can report a proposed diff that was never applied.
                continue
            if not unchanged:
                changed.setdefault(
                    path,
                    "modified"
                    if prior
                    else "changed"
                    if before["truncated"]
                    else "added",
                )
        if identities is not None:
            identities[path] = fingerprint(info)
        reported_change = {"add": "added", "update": "modified"}.get(reported.get(path))
        files.append(
            {
                "path": path,
                "category": category(path),
                "change": changed.get(path) or reported_change or "changed",
                "bytes": info.st_size,
                "sources": [
                    source
                    for source, present in (
                        (executor, path in reported and reported[path] != "delete"),
                        ("workspace", path in changed),
                    )
                    if present
                ],
            }
        )
    return {
        "produced_files": files,
        "produced_files_truncated": omitted_placeholder
        or len(files) == MAX_FILES
        or bool(after and (before["truncated"] or after["truncated"])),
    }


def include_attachments(report, directory, attachments):
    declared = [
        {
            "path": f"{directory}/{item['name']}",
            "category": category(item["name"]),
            "change": "changed",
            "bytes": item["bytes"],
            "sources": ["assets.outputs"],
            "attachment_id": item["attachment_id"],
        }
        for item in attachments
    ]
    files = declared + report["produced_files"]
    report["produced_files"] = files[:MAX_FILES]
    report["produced_files_truncated"] |= len(files) > MAX_FILES
