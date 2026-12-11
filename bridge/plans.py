"""Immutable plan snapshots and their required project-memory evidence."""

import json

from .domain import digest, require


def dependencies(records):
    require(
        isinstance(records, (tuple, list))
        and len(records) <= 8
        and all(isinstance(r, str) and 0 < len(r.strip()) <= 255 for r in records),
        "invalid",
        "最多指定八个有效的 外部记忆记录编号",
    )
    return sorted(set(records))


def fingerprint(body, records, assets):
    return digest([body, records] + ([assets] if assets else []))


def save(db, task, version, body, records, assets):
    db.execute(
        "INSERT INTO plans(task,version,body,hash,required_memory,assets) VALUES(?,?,?,?,?,?)",
        (
            task,
            version,
            body,
            fingerprint(body, records, assets),
            json.dumps(records),
            json.dumps(assets),
        ),
    )


def view(row):
    return {
        "version": row["version"],
        "body": row["body"],
        "hash": row["hash"],
        "required_memory": json.loads(row["required_memory"]),
        "assets": json.loads(row["assets"]),
    }
