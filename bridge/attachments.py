"""Immutable task attachments, provenance and multimodal previews."""

import base64
import hashlib
import io
import json
from pathlib import Path

from PIL import Image

from .domain import OWNER, Fault, require
from .store import uid

TYPES = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".pdf": "application/pdf",
}
MIME = set(TYPES.values())
MAX_BYTES = 4 * 1024 * 1024


def valid_name(name):
    return (
        0 < len(name) <= 160
        and Path(name).name == name
        and name not in (".", "..")
        and all(c.isprintable() and c != "\\" for c in name)
    )


def validate(data, mime):
    require(0 < len(data) <= MAX_BYTES, "invalid", "每个附件须在 4 MiB 以内")
    if mime.startswith("image/"):
        try:
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as img:
                require(
                    Image.MIME[img.format] == mime
                    and img.width * img.height <= 32_000_000,
                    "invalid",
                    "图片格式不符或尺寸过大",
                )
                img.verify()
            with Image.open(io.BytesIO(data)) as img:
                img.load()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise Fault("invalid", "请提供完整有效的 PNG 或 JPEG") from exc


def metadata(row):
    return {
        "attachment_id": row["id"],
        "name": row["name"],
        "mime": row["mime"],
        "sha256": row["hash"],
        "source_ids": json.loads(row["source_ids"]),
        "producing_run": row["producing_run"],
    }


class Attachments:
    def __init__(self, store):
        self.store = store

    def lookup(self, db, actor, task, ident, *, load_data=True):
        fields = "*" if load_data else "private"
        row = db.execute(
            f"SELECT {fields} FROM attachments WHERE task=? AND id=?", (task, ident)
        ).fetchone()
        require(row, "unavailable", "附件不可访问")
        if row["private"]:
            self.store.task(db, actor, task, "private_history")
        return row

    def can_read(self, actor, task, ident):
        with self.store.tx(False) as db:
            self.store.task(db, actor, task)
            return bool(self.lookup(db, actor, task, ident, load_data=False))

    def listing(self, db, actor, task):
        rows = db.execute(
            """SELECT id,name,mime,hash,length(data) AS size,source_ids,producing_run
            FROM attachments WHERE task=? AND (private=0 OR ?=? OR EXISTS(
            SELECT 1 FROM grants WHERE task=? AND actor=? AND permission='private_history'))
            ORDER BY rowid DESC LIMIT 50""",
            (task, actor, OWNER, task, actor),
        )
        return [
            {**metadata(r), "id": r["id"], "hash": r["hash"], "size": r["size"]}
            for r in rows
        ]

    def insert(self, db, task, name, mime, data, sources, *, run=None, private=False):
        ident = uid()
        sha = hashlib.sha256(data).hexdigest()
        db.execute(
            "INSERT INTO attachments(id,task,name,mime,hash,data,source_ids,producing_run,private) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                ident,
                task,
                name,
                mime,
                sha,
                data,
                json.dumps(sources),
                run,
                int(private),
            ),
        )
        self.store.event(db, task, run, "attachment_added", ident)
        return {
            "attachment_id": ident,
            "sha256": sha,
            "name": name,
            "mime": mime,
            "source_ids": sources,
            "producing_run": run,
        }

    def put(self, actor, task, name, mime, encoded, key, source_ids=()):
        require(mime in MIME and valid_name(name), "invalid", "附件名称或类型无效")
        require(
            len(source_ids) <= 8 and len(set(source_ids)) == len(source_ids),
            "invalid",
            "最多指定八个不同来源附件",
        )
        require(len(encoded) <= 4 * ((MAX_BYTES + 2) // 3), "invalid", "附件超过 4 MiB")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise Fault("invalid", "附件需要有效的 base64 内容") from exc
        validate(data, mime)
        sha = hashlib.sha256(data).hexdigest()
        with self.store.tx() as db:
            self.store.task(db, actor, task, "plan")
            sources = [self.lookup(db, actor, task, i) for i in source_ids]
            payload = [task, name, mime, sha] + (
                [list(source_ids)] if source_ids else []
            )
            return self.store.once(
                db,
                actor,
                key,
                "attachment",
                payload,
                lambda: self.insert(
                    db,
                    task,
                    name,
                    mime,
                    data,
                    list(source_ids),
                    private=any(s["private"] for s in sources),
                ),
            )

    def get(self, actor, task, ident):
        with self.store.tx(False) as db:
            self.store.task(db, actor, task)
            row = self.lookup(db, actor, task, ident)
            return {
                **metadata(row),
                "data_base64": base64.b64encode(row["data"]).decode(),
            }
