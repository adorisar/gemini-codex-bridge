"""Read the workspace and task-scoped results through the same path policy."""

import base64
import codecs
import io
import json
import math
import os
import shutil
import stat
import subprocess
from fnmatch import fnmatchcase
from itertools import islice
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from mcp.types import BlobResourceContents, EmbeddedResource, ImageContent, TextContent
from PIL import Image, ImageOps, UnidentifiedImageError

from .domain import Fault, require
from .workspace_edit import workspace_root
from .workspace_git import workspace_diff
from .workspace_paths import TreeScan, opened, parts, read_bytes
from .worktree import LIVE_STATES

IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
MOVIES = {".gif", ".mp4", ".mov", ".m4v", ".webm"}
CODE = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".sh",
    ".bash",
    ".zsh",
    ".css",
    ".scss",
    ".html",
    ".xml",
    ".sql",
    ".go",
    ".rs",
    ".rb",
    ".swift",
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cs",
    ".java",
    ".kt",
    ".vue",
    ".svelte",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
}
TEXT = CODE | {".log", ".md", ".txt", ".csv", ".tsv", ".rst", ".svg"}
TEXT_NAMES = {"dockerfile", "makefile", "readme", "license", "gemfile", "rakefile"}
PAGE_SIZE = 50
TEXT_PAGE_BYTES = 24_000
TEXT_SCAN_BYTES = 8 * 1024 * 1024
SEARCH_FILE_BYTES = 256 * 1024
SEARCH_TOTAL_BYTES = 24 * 1024 * 1024
PDF_BYTES = 4 * 1024 * 1024


def is_text(name):
    return Path(name).suffix.lower() in TEXT or Path(name).name.lower() in TEXT_NAMES


def result_root(store, db, actor, row):
    binding = db.execute(
        "SELECT thread FROM bindings WHERE task=? AND version=?",
        (row["id"], row["binding"]),
    ).fetchone()
    root = store.settings.result_roots.get(binding["thread"]) if binding else None
    if store.settings.is_workspace_owner(actor):
        return root or ""
    require(root, "unavailable", "本次绑定没有可浏览的成果目录")
    store.task(db, actor, row["id"], "history")
    store.task(db, actor, row["id"], "private_history")
    return root


def discovery(store, db, actor, task):
    try:
        row = store.read_target(db, actor, task)
        if row["worktree_path"] and row["worktree_state"] not in LIVE_STATES:
            return None
        root = result_root(store, db, actor, row)
    except Fault as exc:
        if exc.code != "unavailable":
            raise
        return None
    return {
        "browse": "browse_results",
        "view": "view_result_file",
        "root_directory": "",
        **(
            {"workspace_path": root} if store.settings.is_workspace_owner(actor) else {}
        ),
    }


def kind(name):
    ext = Path(name).suffix.lower()
    if ext in IMAGES:
        return "image"
    if ext in MOVIES:
        return "animation"
    if is_text(name):
        return "text"
    if ext == ".pdf":
        return "pdf"
    return "project_metadata" if ext == ".cmo3" else "file"


def page(entries, offset, truncated=False):
    end = offset + PAGE_SIZE
    return {
        "entries": entries[offset:end],
        "next_offset": end if len(entries) > end else None,
        "truncated": truncated,
    }


def glob_directory(pattern):
    prefix = []
    for name in pattern.split("/")[:-1]:
        if any(wildcard in name for wildcard in "*?["):
            break
        prefix.append(name)
    if prefix:
        # A literal prefix can narrow the traversal, but must follow the path policy.
        require(all(prefix), "invalid", "文件匹配式须使用相对路径")
        parts("/".join(prefix))
    return "/".join(prefix)


class FileTarget(NamedTuple):
    task_id: str
    binding: int
    directory: str
    worktree_path: str
    worktree_state: str


class ResultFiles:
    def __init__(self, store):
        self.store = store

    def target(self, actor, task, scope="results"):
        with self.store.tx(False) as db:
            if scope == "workspace":
                require(
                    self.store.settings.is_workspace_owner(actor),
                    "unavailable",
                    "仅本机所有者可浏览整个工作区",
                )
            row = self.store.read_target(db, actor, task)
            directory = (
                "" if scope == "workspace" else result_root(self.store, db, actor, row)
            )
            return FileTarget(
                row["id"],
                row["binding"],
                directory,
                row["worktree_path"],
                row["worktree_state"],
            )

    def file_workspace(self, target, scope, workspace):
        require(
            scope == "workspace" or workspace in (None, ""),
            "invalid",
            "选择工作区时请使用 workspace 范围",
        )
        if workspace in (None, "") and target.worktree_path:
            path = Path(target.worktree_path)
            require(
                target.worktree_state in LIVE_STATES
                and self.store.match_workspace(path) == path,
                "workspace_mismatch",
                "任务的 worktree 未启用或目录不可用",
            )
            return path
        return self.store.resolve_workspace_arg(workspace)

    def browse(
        self, actor, task, directory="", offset=0, *, scope="results", workspace=None
    ):
        require(offset >= 0, "invalid", "分页位置无效")
        target = self.target(actor, task, scope)
        root = self.file_workspace(target, scope, workspace)
        scan = TreeScan(30_000)
        entries = []
        with opened(root, target.directory, directory, directory=True) as fd:
            for name, info in scan.entries(fd):
                typ = "directory" if stat.S_ISDIR(info.st_mode) else kind(name)
                if typ == "file" and scope == "results":
                    continue
                entries.append(
                    {
                        "path": str(Path(directory) / name),
                        "kind": typ,
                        "bytes": info.st_size if typ != "directory" else None,
                    }
                )
        entries.sort(key=lambda e: (e["kind"] != "directory", e["path"]))
        self.check_target(actor, task, target, scope)
        return page(entries, offset, scan.truncated)

    def check_target(self, actor, task, target, scope):
        require(
            self.target(actor, task, scope) == target, "stale_binding", "请刷新绑定"
        )

    def search(self, actor, task, query, glob="", offset=0, *, workspace=None):
        query = query.strip().casefold()
        require(
            0 < len(query) <= 256 and len(glob) <= 256 and 0 <= offset <= 6_000,
            "invalid",
            "请输入有效的查询、文件匹配式和偏移",
        )
        target = self.target(actor, task, "workspace")
        workspace = self.file_workspace(target, "workspace", workspace)
        directory = glob_directory(glob)
        scan = TreeScan(6_000)
        bytes_left = SEARCH_TOTAL_BYTES
        content_truncated = False
        entries = []
        with opened(workspace, "", directory, directory=True, skip_dataless=True) as fd:
            for path, info in scan.walk(fd, directory):
                if len(entries) > offset + PAGE_SIZE:
                    break
                if stat.S_ISDIR(info.st_mode):
                    continue
                name = Path(path).name
                if glob and not (fnmatchcase(path, glob) or fnmatchcase(name, glob)):
                    continue
                if query in name.casefold():
                    entries.append({"path": path, "match": "name"})
                    continue
                if not is_text(path):
                    continue
                max_bytes = min(SEARCH_FILE_BYTES, bytes_left)
                if not max_bytes:
                    content_truncated = True
                    continue
                try:
                    with opened(
                        workspace, "", path, directory=False, skip_dataless=True
                    ) as source:
                        data = read_bytes(source, max_bytes)
                        content_truncated |= len(data) < os.fstat(source).st_size
                except Fault as exc:
                    content_truncated |= exc.code == "dataless"
                    continue
                bytes_left -= len(data)
                if b"\x00" in data:
                    continue
                content = data.decode("utf-8-sig", errors="replace")
                folded = content.casefold()
                if (match := folded.find(query)) >= 0:
                    line = folded.count("\n", 0, match) + 1
                    row = content.split("\n")[line - 1]
                    start = max(0, row.casefold().find(query) - 60)
                    entries.append(
                        {
                            "path": path,
                            "match": "text",
                            "line": line,
                            "snippet": row[start : start + 240],
                        }
                    )
        self.check_target(actor, task, target, "workspace")
        return page(entries, offset, scan.truncated or content_truncated)

    def read(self, actor, task, path, start_line, end_line, *, workspace=None):
        require(is_text(path), "invalid", "请选择可按行读取的文本文件")
        require(
            1 <= start_line <= min(end_line, TEXT_SCAN_BYTES + 1),
            "invalid",
            "行号范围无效",
        )
        if task is None:
            with self.store.tx(False) as db:
                root = workspace_root(self.store, db, actor, workspace, None)
        else:
            target = self.target(actor, task, "workspace")
            root = self.file_workspace(target, "workspace", workspace)
        with opened(root, "", path, directory=False) as fd:
            data = read_bytes(fd, TEXT_SCAN_BYTES)
            scan_truncated = len(data) < os.fstat(fd).st_size
        require(b"\x00" not in data, "invalid", "文件包含二进制内容")
        if scan_truncated:
            data = data[: data.rfind(b"\n") + 1]
        stop = min(end_line, start_line + 199)
        lines = list(islice(io.BytesIO(data), start_line - 1, stop + 1))
        selected = []
        available = TEXT_PAGE_BYTES
        page_truncated = False
        for line in lines[: stop - start_line + 1]:
            if len(line) > available and selected:
                break
            selected.append(line[:available])
            page_truncated = len(line) > available
            available -= len(selected[-1])
        last = start_line - 1 + len(selected)
        if task is not None:
            self.check_target(actor, task, target, "workspace")
        return {
            "path": path,
            "start_line": start_line,
            "end_line": last,
            "text": b"".join(selected).decode(
                "utf-8-sig" if start_line == 1 else "utf-8", errors="replace"
            ),
            "next_start_line": last + 1 if len(selected) < len(lines) else None,
            "truncated": page_truncated or scan_truncated,
        }

    def git_diff(self, actor, task, path="", *, workspace=None):
        target = self.target(actor, task, "workspace")
        root = self.file_workspace(target, "workspace", workspace)
        result = workspace_diff(
            root, path, managed_repo=self.store.worktree_repository(root)
        )
        self.check_target(actor, task, target, "workspace")
        return result

    def view(
        self,
        actor,
        task,
        path,
        seconds=0.0,
        offset=0,
        *,
        scope="results",
        workspace=None,
    ):
        ext = Path(path).suffix.lower()
        typ = kind(path)
        require(
            typ != "file"
            and math.isfinite(seconds)
            and 0 <= seconds <= 86400
            and offset >= 0,
            "invalid",
            "请选择目录列出的文件、有效秒数和文本偏移",
        )
        target = self.target(actor, task, scope)
        root = self.file_workspace(target, scope, workspace)
        document = None
        with opened(root, target.directory, path, directory=False) as fd:
            size = os.fstat(fd).st_size
            meta = {"path": path, "kind": typ, "bytes": size}
            image = None
            if typ == "text":
                require(offset <= size, "invalid", "偏移超出文件")
                os.lseek(fd, offset, os.SEEK_SET)
                data = read_bytes(fd, 12000)
                # Keep page boundaries between complete UTF-8 characters.

                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                meta["text"] = decoder.decode(data, final=offset + len(data) >= size)
                end = offset + len(data) - len(decoder.getstate()[0])
                meta["next_offset"] = end if end < size else None
            elif ext in IMAGES:
                image = still(fd)
            elif ext in MOVIES:
                image = frame(self.store.settings.result_ffmpeg, fd, ext, seconds)
                meta["requested_seconds"] = seconds
            elif typ == "pdf":
                if (
                    size <= PDF_BYTES
                    and len(data := read_bytes(fd, PDF_BYTES + 1)) <= PDF_BYTES
                ):
                    require(data.startswith(b"%PDF-"), "invalid", "请选择有效的 PDF")
                    document = EmbeddedResource(
                        type="resource",
                        resource=BlobResourceContents(
                            uri="workspace:/" + quote(path),
                            mimeType="application/pdf",
                            blob=base64.b64encode(data).decode(),
                        ),
                    )
                else:
                    meta["note"] = "PDF 超过 4 MiB，只返回文件信息。"
            else:
                meta["note"] = "Cubism 可编辑工程。请在预览目录查看渲染结果。"
        if image and self.store.settings.result_inspector:
            try:
                inspected = subprocess.run(
                    [self.store.settings.result_inspector],
                    input=image,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=30,
                )
                meta["local_vision_observations"] = json.loads(inspected.stdout)
                meta["observation_source"] = (
                    "Mac Vision on this exact frame. Text boxes use normalized top-left coordinates; labels are machine estimates."
                )
            except (OSError, subprocess.SubprocessError, ValueError):
                meta["observation_source"] = (
                    "Local recognition unavailable for this frame."
                )
        self.check_target(actor, task, target, scope)
        blocks = [TextContent(type="text", text=json.dumps(meta, ensure_ascii=False))]
        if image:
            blocks.insert(
                0,
                ImageContent(
                    type="image",
                    mimeType="image/jpeg",
                    data=base64.b64encode(image).decode(),
                ),
            )
        if document:
            blocks.append(document)
        return blocks


def still(fd):
    try:
        with (
            os.fdopen(os.dup(fd), "rb") as f,
            Image.open(f, formats=["PNG", "JPEG", "WEBP"]) as im,
        ):
            require(
                im.width * im.height <= 32_000_000, "invalid", "图片分辨率超过读取上限"
            )
            return jpeg(im)
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        ValueError,
    ) as exc:
        raise Fault("invalid", "无法解码这张图片") from exc


def jpeg(im):
    im.thumbnail((1600, 1600))
    rgba = ImageOps.exif_transpose(im).convert("RGBA")
    background = Image.new("RGB", rgba.size, "white")
    background.paste(rgba, mask=rgba.getchannel("A"))
    buf = io.BytesIO()
    background.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def frame(binary, fd, ext, seconds):
    exe = binary or shutil.which("ffmpeg")
    require(exe, "config", "请在本机配置 result_ffmpeg")
    cmd = [
        str(exe),
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-max_pixels",
        "32000000",
        "-threads",
        "2",
        "-f",
        {".gif": "gif", ".webm": "matroska"}.get(ext, "mov"),
        *(["-enable_drefs", "0"] if ext in {".mov", ".mp4", ".m4v"} else []),
        "-i",
        f"/dev/fd/{fd}",
        "-ss",
        str(seconds),
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-vf",
        "scale=w='min(iw,1280)':h='min(ih,1280)':force_original_aspect_ratio=decrease",
        "-threads",
        "1",
        "-c:v",
        "mjpeg",
        "-q:v",
        "3",
        "-f",
        "image2pipe",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            cmd,
            pass_fds=(fd,),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=25,
        )
    except subprocess.TimeoutExpired as exc:
        raise Fault("timeout", "抽帧超时，请选择更靠前的时间点") from exc
    require(
        result.returncode == 0 and result.stdout.startswith(b"\xff\xd8"),
        "invalid",
        "该时间点没有可解码的画面",
    )
    return result.stdout
