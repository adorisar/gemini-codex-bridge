"""Bounded line and keyword reads from an owner-selected workspace."""

import codecs
import os

from .domain import Fault, require
from .workspace_edit import CREDENTIAL, FILE_LIMIT, workspace_root
from .workspace_paths import opened, parts, read_bytes

CONTENT_LIMIT = 48_000


def integer(spec, key, default):
    value = spec.get(key, default)
    require(type(value) is int, "invalid", f"{key} must be an integer")
    return value


def windows(spec, lines):
    if "keyword" in spec or "symbol" in spec:
        require(
            not ({"start_line", "end_line"} & spec.keys())
            and not ("symbol" in spec and "keyword" in spec),
            "invalid",
            "Choose a line range, keyword or symbol",
        )
        needle = spec.get("keyword", spec.get("symbol"))
        require(isinstance(needle, str) and needle, "invalid", "Expected search text")
        needle = needle.casefold()
        context = max(0, min(60, integer(spec, "context_lines", 12)))
        limit = max(1, min(5, integer(spec, "max_matches", 3)))
        ranges = []
        for index, line in enumerate(lines):
            if needle in line.casefold():
                start, end = (
                    max(0, index - context),
                    min(len(lines), index + context + 1),
                )
                if ranges and start <= ranges[-1][1]:
                    ranges[-1] = (ranges[-1][0], end)
                else:
                    ranges.append((start, end))
                limit -= 1
                if not limit:
                    break
        return ranges

    start = integer(spec, "start_line", 1)
    end = start + 119 if spec.get("end_line") is None else integer(spec, "end_line", 0)
    require(1 <= start <= end, "invalid", "Invalid line range")
    return [(max(0, min(start, len(lines)) - 1), min(end, len(lines)))]


def file_prefix(parent, path):
    names = parts(path)
    require(
        names and not any(map(CREDENTIAL.fullmatch, names)),
        "invalid",
        "Invalid file path",
    )
    with opened(parent, "", path, directory=False, skip_dataless=True) as fd:
        data = read_bytes(fd, FILE_LIMIT)
        truncated = os.fstat(fd).st_size > len(data)
    require(b"\0" not in data, "invalid", "Expected a UTF-8 text file")
    try:
        # A bounded prefix may end in the middle of a UTF-8 character.
        decoder = codecs.getincrementaldecoder("utf-8-sig")()
        return decoder.decode(data, final=not truncated), truncated
    except UnicodeError as exc:
        raise Fault("invalid", "Expected a UTF-8 text file") from exc


def read_slice(content, spec, remaining):
    lines = content.splitlines()
    chunks = []
    for start, end in windows(spec, lines):
        for i in range(start, end):
            row = ("\n" if chunks else "") + f"{i + 1}: {lines[i]}"
            if len(row) > remaining:
                chunks.append(row[:remaining])
                return "".join(chunks), True
            chunks.append(row)
            remaining -= len(row)
    return "".join(chunks), False


def read_slices(store, actor, slices, workspace=None, task_id=None):
    with store.tx(False) as db:
        root = workspace_root(store, db, actor, workspace, task_id)
    require(
        isinstance(slices, list) and 1 <= len(slices) <= 16,
        "invalid",
        "Expected 1 to 16 slices",
    )
    results, remaining, truncated = [], CONTENT_LIMIT, False
    files = {}
    with opened(root, "", "", directory=True, skip_dataless=True) as parent:
        for spec in slices:
            path = spec.get("path") if isinstance(spec, dict) else None
            try:
                require(
                    isinstance(path, str),
                    "invalid",
                    "Expected a workspace-relative path",
                )
                if path not in files:
                    files[path] = file_prefix(parent, path)
                prefix, file_truncated = files[path]
                content, clipped = read_slice(prefix, spec, remaining)
                results.append({"path": path, "text": content})
                remaining -= len(content)
                truncated |= clipped or file_truncated
            except Fault as exc:
                results.append(
                    {
                        "path": path[:1024] if isinstance(path, str) else None,
                        "error": exc.code,
                        "detail": exc.action,
                    }
                )
    return {"workspace": str(root), "slices": results, "truncated": truncated}
