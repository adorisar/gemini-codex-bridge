"""Task-scoped publication policy, confirmed requests, and durable queue records."""

import json
import os
import time
import unicodedata
from pathlib import Path

from .domain import FINISHED, OWNER, Fault, digest, require
from .drive_files import (
    AUTO_BYTES,
    LIMITS,
    MANUAL_BYTES,
    MAX_FILES,
    VIDEO_TYPES,
    check_media,
    destination_id,
    drive_root,
    safe_stem,
)
from .produced_files import fingerprint
from .store import uid
from .workspace_paths import allowed_name, opened, relative_path

GRACE_SECONDS = 7 * 86400
MAX_REQUEST_PATHS = 64


def manifest_path(job):
    kind, ident = ("runs", job["run"]) if job["run"] else ("manual", job["id"])
    return f"{job['slug']}/{kind}/{ident}/manifest.json"


def grant_generation(db, actor, task):
    row = db.execute(
        "SELECT generation FROM grant_versions WHERE task=? AND actor=?",
        (task, actor),
    ).fetchone()
    return row[0] if row else 0


def private_binding(db, task, version):
    row = db.execute(
        "SELECT private FROM bindings WHERE task=? AND version=?", (task, version)
    ).fetchone()
    return bool(row and row["private"])


def _under(path, root):
    return path.startswith(root + "/")


def _overlap(a, b):
    x, y = (unicodedata.normalize("NFC", p).casefold() for p in (a, b))
    return x == y or _under(x, y) or _under(y, x)


class Selection:
    def __init__(self, *, manual=False, large_video=False):
        self.manual = manual
        self.large_video = large_video
        self.used_large_video = False
        self.sources, self.skipped = [], []
        self.total = 0

    def consider(self, source):
        extension = Path(source["name"]).suffix.lower()
        size = source["bytes"]
        extra = (
            self.large_video and extension in VIDEO_TYPES and size > LIMITS[extension]
        )
        if extension not in LIMITS:
            reason = "file_type"
        elif extension == ".md" and not self.manual and source["kind"] == "workspace":
            reason = "review_document"
        elif extra and self.used_large_video:
            reason = "large_video_limit"
        elif not 0 < size <= (MANUAL_BYTES if extra else LIMITS[extension]):
            reason = "size_limit"
        elif len(self.sources) >= MAX_FILES or self.total + size > (
            MANUAL_BYTES if self.manual else AUTO_BYTES
        ):
            reason = "batch_limit"
        else:
            self.total += size
            self.used_large_video |= extra
            self.sources.append(source)
            return
        self.exclude(source.get("path", source["name"]), reason)

    def exclude(self, path, reason):
        self.skipped.append({"path": path, "reason": reason})


class DriveMirror:
    def __init__(self, store):
        self.store = store
        self.directory = store.settings.drive_mirror_dir

    @staticmethod
    def policy(db, task):
        return db.execute(
            "SELECT * FROM drive_policies WHERE task=?", (task,)
        ).fetchone()

    def set_policy(self, actor, task, mode, roots=(), alias=None):
        require(actor == OWNER, "unavailable", "只有本机所有者可修改发布策略")
        require(mode in ("off", "manual", "auto"), "invalid", "发布模式无效")
        if mode != "off":
            require(self.directory, "drive_disabled", "请先登记 drive_mirror_dir")
            require(1 <= len(roots) <= 8, "invalid", "请选择 1 至 8 个专用交付目录")
            require(
                all(relative_path(None, root) for root in roots),
                "invalid",
                "请选择工作区内允许访问的相对交付目录",
            )
            roots = sorted(set(roots))
            for root in roots:
                with opened(self.store.settings.workspace, "", root, directory=True):
                    pass
            with drive_root(self.directory) as root:
                dest = destination_id(self.directory, root)
        with self.store.tx() as db:
            task = self.store.read_target(db, actor, task)["id"]
            old = self.policy(db, task)
            if mode == "off":
                db.execute(
                    "UPDATE drive_policies SET mode='off',revision=revision+1 WHERE task=? AND mode!='off'",
                    (task,),
                )
                return {"task_id": task, "mode": mode}
            for other in db.execute(
                "SELECT mode,roots FROM drive_policies WHERE task!=? AND mode!='off'",
                (task,),
            ):
                if mode == "auto" or other["mode"] == "auto":
                    require(
                        not any(
                            _overlap(a, b)
                            for a in roots
                            for b in json.loads(other["roots"])
                        ),
                        "root_conflict",
                        "自动发布使用的交付目录应为任务独占",
                    )
            slug = f"{safe_stem(alias or 'task', 48)}-{digest(task)[:12]}"
            if old:
                require(
                    not alias or slug == old["slug"],
                    "invalid",
                    "已登记的任务目录名固定",
                )
                slug = old["slug"]
            values = (
                mode,
                json.dumps(roots, ensure_ascii=False),
                str(self.directory),
                dest,
            )
            db.execute(
                """INSERT INTO drive_policies(task,revision,slug,mode,roots,directory,destination)
                   VALUES(?,1,?,?,?,?,?)
                   ON CONFLICT(task) DO UPDATE SET revision=drive_policies.revision+1,
                       mode=excluded.mode,roots=excluded.roots,directory=excluded.directory,
                       destination=excluded.destination
                   WHERE (drive_policies.mode,drive_policies.roots,drive_policies.directory,drive_policies.destination)
                      != (excluded.mode,excluded.roots,excluded.directory,excluded.destination)""",
                (task, slug, *values),
            )
            return {
                "task_id": task,
                "mode": mode,
                "directory": self.relative_directory(slug),
                "roots": roots,
            }

    def relative_directory(self, slug):
        return f"{self.directory.name}/{slug}"

    def _manual_selection(self, actor, reference, paths, large_video):
        require(
            self.store.settings.is_workspace_owner(actor),
            "unavailable",
            "仅登记的所有者可核对 Drive 发布",
        )
        require(1 <= len(paths) <= MAX_REQUEST_PATHS, "invalid", "请选择明确的文件路径")
        with self.store.tx(False) as db:
            task = self.store.read_target(db, actor, reference)
            policy = self.policy(db, task["id"])
            require(
                self.directory
                and policy
                and policy["mode"] != "off"
                and policy["directory"] == str(self.directory),
                "drive_disabled",
                "请先在本机启用该任务的 Drive 发布",
            )
            private = private_binding(db, task["id"], task["binding"])
            if private:
                self.store.task(db, actor, task["id"], "private_history")
        selection = Selection(manual=True, large_video=large_video)
        roots = json.loads(policy["roots"])
        for path in dict.fromkeys(paths):
            if not relative_path(None, path):
                selection.exclude(None, "path_blocked")
                continue
            if not any(_under(path, root) for root in roots):
                selection.exclude(path, "outside_delivery_root")
                continue
            try:
                extension = Path(path).suffix.lower()
                require(extension in LIMITS, "file_type", "文件类型不可发布")
                with opened(
                    self.store.settings.workspace, "", path, directory=False
                ) as fd:
                    identity = fingerprint(os.fstat(fd))
                    cap = (
                        MANUAL_BYTES
                        if large_video and extension in VIDEO_TYPES
                        else LIMITS[extension]
                    )
                    require(0 < identity[2] <= cap, "size_limit", "文件大小超限")
                    check_media(fd, extension, identity[2])
                    require(
                        fingerprint(os.fstat(fd)) == identity,
                        "source_changed",
                        "文件在核对期间变动",
                    )
                selection.consider(
                    {
                        "kind": "workspace",
                        "path": path,
                        "name": Path(path).name,
                        "bytes": identity[2],
                        "fingerprint": identity,
                    }
                )
            except Fault as exc:
                selection.exclude(
                    path, "file_unavailable" if exc.code == "unavailable" else exc.code
                )
        with self.store.tx(False) as db:
            require(
                self.store.task(db, actor, task["id"])["binding"] == task["binding"]
                and self.policy(db, task["id"])["revision"] == policy["revision"],
                "stale_preview",
                "任务绑定或发布策略已经变化",
            )
            if private:
                self.store.task(db, actor, task["id"], "private_history")
        return task, policy, private, selection

    def preview(self, actor, task, paths, large_video=False):
        task, policy, private, selection = self._manual_selection(
            actor, task, paths, large_video
        )
        preview = self._preview(task, policy, private, selection)
        preview.pop("confirmation")
        return preview

    def _preview(self, task, policy, private, selection):
        return {
            "task_id": task["id"],
            "directory": self.relative_directory(policy["slug"]),
            "private": private,
            "files": [
                {"path": item["path"], "bytes": item["bytes"]}
                for item in selection.sources
            ],
            "bytes": selection.total,
            "skipped": selection.skipped,
            "confirmation": digest(
                [
                    task["id"],
                    task["binding"],
                    policy["revision"],
                    policy["destination"],
                    selection.sources,
                    selection.skipped,
                ]
            )
            if selection.sources
            else None,
        }

    def manual(
        self,
        actor,
        reference,
        paths,
        *,
        large_video=False,
        confirm=None,
        request_key=None,
    ):
        require(actor == OWNER, "unavailable", "请由本机所有者确认 Drive 发布")
        task, policy, private, selection = self._manual_selection(
            actor, reference, paths, large_video
        )
        preview = self._preview(task, policy, private, selection)
        if confirm is None:
            return {
                **preview,
                "local_destination": str(self.directory / policy["slug"]),
            }
        require(
            preview["confirmation"] and preview["confirmation"] == confirm,
            "stale_preview",
            "文件或发布策略有变化，请重新核对",
        )
        with self.store.tx() as db:
            require(
                self.store.task(db, actor, task["id"])["binding"] == task["binding"]
                and self.policy(db, task["id"])["revision"] == policy["revision"],
                "stale_preview",
                "请重新核对任务绑定和发布策略",
            )
            return self.store.once(
                db,
                actor,
                request_key or "drive-publish:" + confirm,
                "drive_publish",
                [task["id"], confirm],
                lambda: self._queue(db, task, policy, actor, private, selection),
            )

    def enqueue_run(self, db, run, report, identities):
        # This executes in the worker's settlement transaction. No file or
        # FileProvider operations are allowed here.
        if not self.directory:
            return
        policy = self.policy(db, run["task"])
        if not policy or policy["mode"] != "auto":
            return
        selection = Selection()
        task = db.execute("SELECT * FROM tasks WHERE id=?", (run["task"],)).fetchone()
        private = run["private"] or private_binding(db, run["task"], run["binding"])
        reason = None
        if private:
            reason = "private"
        elif policy["directory"] != str(self.directory):
            reason = "destination_changed"
        elif task["binding"] != run["binding"]:
            reason = "binding_changed"
        else:
            try:
                self.store.task(db, run["actor"], run["task"], "execute")
            except Fault:
                reason = "permission_revoked"
        if not reason:
            for attachment in report.get("attachments", []):
                row = db.execute(
                    """SELECT id,name,private,hash,length(data) AS bytes FROM attachments
                       WHERE id=? AND task=? AND producing_run=?""",
                    (attachment["attachment_id"], run["task"], run["id"]),
                ).fetchone()
                if row and not row["private"] and allowed_name(row["name"]):
                    selection.consider(
                        {
                            "kind": "attachment",
                            "attachment_id": row["id"],
                            "name": row["name"],
                            "bytes": row["bytes"],
                            "sha256": row["hash"],
                        }
                    )
            roots = json.loads(policy["roots"])
            for entry in report["produced_files"]:
                path = entry["path"]
                if path in identities and any(_under(path, root) for root in roots):
                    selection.consider(
                        {
                            "kind": "workspace",
                            "path": path,
                            "name": Path(path).name,
                            "bytes": entry["bytes"],
                            "fingerprint": identities[path],
                        }
                    )
        self._queue(
            db,
            task,
            policy,
            run["actor"],
            private,
            selection,
            run=run["id"],
            reason=reason,
            truncated=report["produced_files_truncated"],
        )

    def _queue(
        self,
        db,
        task,
        policy,
        actor,
        private,
        selection,
        *,
        run=None,
        reason=None,
        truncated=False,
    ):
        ident = uid()
        state = "pending" if selection.sources else "skipped"
        db.execute(
            """INSERT INTO drive_publications(
                   id,task,run,binding,actor,grant_generation,private,policy_revision,
                   directory,destination,slug,state,sources,skipped,index_truncated,error
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(run) DO NOTHING""",
            (
                ident,
                task["id"],
                run,
                task["binding"],
                actor,
                grant_generation(db, actor, task["id"]),
                int(private),
                policy["revision"],
                policy["directory"],
                policy["destination"],
                policy["slug"],
                state,
                json.dumps(selection.sources, ensure_ascii=False),
                json.dumps(selection.skipped, ensure_ascii=False),
                int(truncated),
                (reason or "no_eligible_files") if state == "skipped" else None,
            ),
        )
        return {"publish_id": ident, "state": state}

    def authorize_job(self, db, job):
        policy = self.policy(db, job["task"])
        require(
            self.directory
            and policy
            and policy["revision"] == job["policy_revision"]
            and str(self.directory) == job["directory"]
            and policy["destination"] == job["destination"]
            and policy["mode"] in (("auto",) if job["run"] else ("manual", "auto")),
            "policy_changed",
            "发布策略或目的地已变更，请重新确认",
        )
        task = self.store.task(
            db, job["actor"], job["task"], "execute" if job["run"] else "read"
        )
        require(task["binding"] == job["binding"], "binding_changed", "任务绑定已变更")
        require(
            grant_generation(db, job["actor"], job["task"]) == job["grant_generation"],
            "permission_revoked",
            "任务授权已经变化",
        )
        if job["run"]:
            run = db.execute(
                "SELECT state,private FROM runs WHERE id=?", (job["run"],)
            ).fetchone()
            require(
                run
                and run["state"] == "completed"
                and not run["private"]
                and not private_binding(db, job["task"], job["binding"]),
                "private",
                "私有执行需要本机逐批确认",
            )

    def status(self, actor, reference, publish_id):
        with self.store.tx(False) as db:
            task = self.store.read_target(db, actor, reference)
            job = db.execute(
                "SELECT * FROM drive_publications WHERE task=? AND id=?",
                (task["id"], publish_id),
            ).fetchone()
            require(job, "unavailable", "Drive 发布不可访问")
            return self.describe(db, actor, job)

    def for_run(self, db, actor, run):
        job = db.execute(
            "SELECT * FROM drive_publications WHERE run=?", (run["id"],)
        ).fetchone()
        if job:
            return self.describe(db, actor, job)
        policy = self.policy(db, run["task"]) if self.directory else None
        if not policy or policy["mode"] == "off":
            return {"state": "off"}
        if policy["mode"] == "manual":
            return {"state": "manual"}
        if run["state"] not in FINISHED:
            return {"state": "waiting_run"}
        return {"state": "skipped", "error": "no_publication"}

    def describe(self, db, actor, job):
        if job["private"]:
            self.store.task(db, actor, job["task"], "private_history")
        published = job["state"] == "local_ready"
        sources = json.loads(job["sources"])
        copied = db.execute(
            """SELECT r.position,o.name,o.bytes,o.sha256 FROM drive_refs r
               JOIN drive_objects o ON o.id=r.object
               WHERE r.publication=? AND o.fingerprint IS NOT NULL ORDER BY r.position""",
            (job["seq"],),
        ).fetchall()
        return {
            "publish_id": job["id"],
            "sequence": job["seq"],
            "state": job["state"],
            "selected": len(sources),
            "files_done": len(copied),
            "skipped": json.loads(job["skipped"]),
            "index_truncated": bool(job["index_truncated"]),
            "error": job["error"],
            "action": job["action"],
            "retry_at": job["retry_at"],
            "manifest_path": manifest_path(job) if published else None,
            "files": [
                {
                    "name": sources[r["position"]]["name"],
                    "path": f"{job['slug']}/files/{r['name']}",
                    "bytes": r["bytes"],
                    "sha256": r["sha256"],
                }
                for r in copied
            ]
            if published
            else [],
        }

    def retry(self, actor, ident):
        require(actor == OWNER, "unavailable", "仅本机所有者可重试发布")
        with self.store.tx() as db:
            job = db.execute(
                "SELECT * FROM drive_publications WHERE id=?", (ident,)
            ).fetchone()
            require(
                job and job["state"] in ("failed", "retry_wait"),
                "invalid",
                "请选择可重试的发布",
            )
            require(
                job["error"] != "source_changed",
                "source_changed",
                "源文件变动，请重新发起发布",
            )
            self.authorize_job(db, job)
            db.execute(
                """UPDATE drive_publications SET state='pending',attempts=0,
                   retry_at=NULL,error=NULL,action=NULL WHERE id=?""",
                (ident,),
            )
        return {"publish_id": ident, "state": "pending"}

    def pin(self, actor, ident, pinned=True):
        require(actor == OWNER, "unavailable", "仅本机所有者可固定归档")
        with self.store.tx() as db:
            changed = db.execute(
                "UPDATE drive_publications SET pinned=? WHERE id=? AND state='local_ready'",
                (int(pinned), ident),
            ).rowcount
            require(changed, "unavailable", "该发布尚不可固定")
        return {"publish_id": ident, "pinned": pinned}

    def prune_plan(self, db, actor, reference):
        require(actor == OWNER, "unavailable", "仅本机所有者可清理 Drive 归档")
        task = self.store.read_target(db, actor, reference)["id"]
        policy = self.policy(db, task)
        require(
            self.directory and policy and policy["directory"] == str(self.directory),
            "drive_disabled",
            "请核对任务登记的 Drive 目录",
        )
        rows = db.execute(
            """SELECT * FROM drive_publications WHERE task=? AND destination=?
               AND state IN ('local_ready','pruning') ORDER BY seq DESC""",
            (task, policy["destination"]),
        ).fetchall()
        keep = {
            row["seq"]
            for row in [r for r in rows if r["state"] == "local_ready"][
                : self.store.settings.drive_mirror_keep
            ]
        }
        cutoff = time.time() - GRACE_SECONDS
        selected = [
            r
            for r in rows
            if r["state"] == "pruning"
            or (r["seq"] not in keep and not r["pinned"] and r["ready_at"] <= cutoff)
        ]
        selections = {r["seq"] for r in selected}
        refs = {}
        for row in db.execute(
            """SELECT o.*,r.publication FROM drive_objects o JOIN drive_refs r ON r.object=o.id
               WHERE task=? AND destination=? AND owned=1 ORDER BY o.id""",
            (task, policy["destination"]),
        ):
            groups = refs.setdefault(row["id"], (row, set()))
            groups[1].add(row["publication"])
        removable = [
            dict(row) for row, used_by in refs.values() if used_by <= selections
        ]
        plan = {
            "task_id": task,
            "destination": policy["destination"],
            "slug": policy["slug"],
            "publications": [
                {
                    "id": row["id"],
                    "sequence": row["seq"],
                    "path": manifest_path(row),
                    "sha256": row["manifest_sha"],
                }
                for row in selected
            ],
            "objects": [
                {
                    "id": row["id"],
                    "path": f"{policy['slug']}/files/{row['name']}",
                    "sha256": row["sha256"],
                    "bytes": row["bytes"],
                    "fingerprint": row["fingerprint"],
                }
                for row in removable
            ],
        }
        return {**plan, "confirmation": digest(plan)}

    def prune_preview(self, actor, task):
        with self.store.tx(False) as db:
            plan = self.prune_plan(db, actor, task)
        return {
            "task_id": plan["task_id"],
            "publications": plan["publications"],
            "files": [item["path"] for item in plan["objects"]],
            "bytes": sum(item["bytes"] for item in plan["objects"]),
            "confirmation": plan["confirmation"],
        }
