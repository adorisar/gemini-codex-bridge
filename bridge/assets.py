"""Pin the bytes and instructions for each input, then collect only declared deliverables."""

import base64
import json
import os
import tempfile
import unicodedata
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .attachments import MAX_BYTES, TYPES, Attachments, validate
from .domain import Fault, require
from .workspace_paths import allowed_name, open_at, opened, read_bytes


class AssetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attachment_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(min_length=1, max_length=4000)


class AssetOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=160)
    source_ids: list[str] = Field(default_factory=list, max_length=8)


class AssetPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inputs: list[AssetInput] = Field(default_factory=list, max_length=8)
    outputs: list[AssetOutput] = Field(default_factory=list, max_length=8)


def manifest(assets):
    if not assets or not (assets.inputs or assets.outputs):
        return {}
    ids = {i.attachment_id for i in assets.inputs}
    require(len(ids) == len(assets.inputs), "invalid", "同一附件的意见请写在同一条")
    require(
        all(i.instruction.strip() for i in assets.inputs),
        "invalid",
        "请说明每份素材的用途",
    )
    names = set()
    for out in assets.outputs:
        normalized = unicodedata.normalize("NFC", out.name).casefold()
        require(
            allowed_name(out.name)
            and Path(out.name).suffix.lower() in TYPES
            and normalized not in names,
            "invalid",
            "输出需要唯一的文件名和受支持的扩展名",
        )
        require(
            (not ids or "source_ids" in out.model_fields_set)
            and len(set(out.source_ids)) == len(out.source_ids)
            and set(out.source_ids) <= ids,
            "invalid",
            "请逐一指定输出的来源编号；独立创作可显式传空列表",
        )
        names.add(normalized)
    return assets.model_dump()


def check_inputs(store, db, actor, task, assets):
    attachments = Attachments(store)
    return [
        attachments.lookup(db, actor, task, i["attachment_id"])
        for i in assets.get("inputs", [])
    ]


def outdir(workspace, run):
    return workspace / (".bridge-output-" + run)


def embedded_input(item, row):
    label = json.dumps({**item, "name": row["name"]}, ensure_ascii=False)
    mime = row["mime"]
    if mime.startswith("image/"):
        block = {
            "type": "image",
            "mimeType": mime,
            "data": base64.b64encode(row["data"]).decode("ascii"),
        }
    else:
        resource = {"uri": f"urn:bridge:attachment:{row['id']}", "mimeType": mime}
        try:
            if mime == "application/pdf":
                resource["blob"] = base64.b64encode(row["data"]).decode("ascii")
            else:
                resource["text"] = row["data"].decode("utf-8")
        except UnicodeDecodeError:
            resource["blob"] = base64.b64encode(row["data"]).decode("ascii")
        block = {"type": "resource", "resource": resource}
    return {"type": "text", "text": "素材与对应要求 " + label}, block


def prepare(store, run, assets, *, embedded=False, workspace=None):
    if not assets:
        return [], ""
    with store.tx(False) as db:
        rows = check_inputs(store, db, run["actor"], run["task"], assets)
        require(
            run["private"] or not any(r["private"] for r in rows),
            "private_input",
            "私有素材需要绑定已授权的私有线程",
        )
    parts = []
    if rows and not embedded:
        cache = store.settings.state / "inputs"
        cache.mkdir(mode=0o700, exist_ok=True)
    for item, row in zip(assets["inputs"], rows, strict=True):
        if embedded:
            parts.extend(embedded_input(item, row))
            continue
        ext = next(ext for ext, mime in TYPES.items() if mime == row["mime"])
        path = cache / (row["id"] + ext)
        tmp = tempfile.NamedTemporaryFile(dir=cache, delete=False)
        try:
            with tmp:
                tmp.write(row["data"])
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        label = json.dumps(
            {**item, "name": row["name"], "path": str(path)}, ensure_ascii=False
        )
        parts.append(
            {"type": "text", "text": "素材与对应要求 " + label, "text_elements": []}
        )
        if row["mime"].startswith("image/"):
            parts.append({"type": "localImage", "path": str(path)})
    outputs = assets.get("outputs", [])
    if not outputs:
        return parts, ""
    workspace = workspace or store.settings.workspace
    directory = outdir(workspace, run["id"])
    directory.mkdir(mode=0o700, exist_ok=True)
    require(
        not directory.is_symlink() and directory.is_dir(), "invalid", "输出目录不可用"
    )
    return parts, "\n请将下列最终交付文件写入本轮目录 " + str(
        directory
    ) + "，保留指定文件名及来源关系。\n" + json.dumps(outputs, ensure_ascii=False)


def collect(store, db, run, specs, *, workspace=None):
    results, errors = [], []
    if not specs:
        return results, errors
    # Open both components without following links; never import paths from response text.
    workspace = workspace or store.settings.workspace
    directory = outdir(workspace, run["id"])
    for spec in specs:
        name = spec["name"]
        try:
            require(allowed_name(name), "invalid", "交付文件路径不可访问")
            with (
                opened(workspace, "", "", directory=True) as root,
                open_at(root, directory.name, directory=True) as parent,
                open_at(parent, name) as fd,
            ):
                require(
                    0 < os.fstat(fd).st_size <= MAX_BYTES,
                    "invalid",
                    "文件大小不受支持",
                )
                data = read_bytes(fd, MAX_BYTES + 1)
            mime = TYPES[Path(name).suffix.lower()]
            validate(data, mime)
            attachment = Attachments(store).insert(
                db,
                run["task"],
                name,
                mime,
                data,
                spec["source_ids"],
                run=run["id"],
                private=run["private"],
            )
            results.append({**attachment, "bytes": len(data)})
        except (OSError, Fault) as exc:
            errors.append(
                {
                    "name": name,
                    "reason": exc.action
                    if isinstance(exc, Fault)
                    else "文件缺失、不可读或为链接",
                }
            )
    return results, errors
