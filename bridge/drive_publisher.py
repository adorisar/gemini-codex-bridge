"""Independent Drive publisher. FileProvider I/O never runs in the bridge worker."""

import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from .config import Settings
from .domain import OWNER, Fault, require
from .drive_files import (
    INDEX_BYTES,
    check_media,
    copy_bytes,
    directory_at,
    drive_root,
    install_file,
    read_index,
    safe_stem,
    staged,
    valid_media,
    verify_object,
)
from .drive_mirror import DriveMirror, manifest_path
from .produced_files import fingerprint
from .store import Store
from .workspace_paths import opened, regular

LOCK_NAME = "drive-publisher.lock"
RETRY_DELAYS = (60, 300, 1800)
PUBLICATION_TIMEOUT = 600
RETRYABLE = {
    "drive_unavailable",
    "stage_unavailable",
    "drive_timeout",
    "publisher_interrupted",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def publisher_lock(settings):
    with opened(settings.state, "", "", directory=True) as parent:
        fd = os.open(
            LOCK_NAME,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            mode=0o600,
            dir_fd=parent,
        )
        try:
            require(regular(os.fstat(fd)), "invalid", "发布进程锁不可用")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Fault(
                    "publisher_busy", "发布进程正在运行，请暂停后再清理"
                ) from exc
            yield fd
        finally:
            os.close(fd)


class DrivePublisher:
    def __init__(self, store):
        self.store = store
        self.settings = store.settings
        self.mirror = DriveMirror(store)

    def claim(self):
        with self.store.tx() as db:
            row = db.execute(
                """SELECT id FROM drive_publications
                   WHERE state='pending' OR (state='retry_wait' AND retry_at<=?)
                   ORDER BY seq LIMIT 1""",
                (time.time(),),
            ).fetchone()
            if not row:
                return None
            job = db.execute(
                """UPDATE drive_publications SET state='publishing',attempts=attempts+1,
                   retry_at=NULL,error=NULL,action=NULL WHERE id=? RETURNING *""",
                (row["id"],),
            ).fetchone()
            return dict(job)

    def failed(self, job, error):
        attempts = job["attempts"]
        delay = (
            RETRY_DELAYS[attempts - 1]
            if (error.code in RETRYABLE and 1 <= attempts <= len(RETRY_DELAYS))
            else None
        )
        with self.store.tx() as db:
            db.execute(
                """UPDATE drive_publications SET state=?,error=?,action=?,retry_at=?
                   WHERE id=? AND state='publishing'""",
                (
                    "retry_wait" if delay else "failed",
                    error.code,
                    error.action,
                    time.time() + delay if delay else None,
                    job["id"],
                ),
            )

    def recover(self):
        # The lock is retained by the transfer child until it exits.
        with self.store.tx(False) as db:
            interrupted = db.execute(
                "SELECT * FROM drive_publications WHERE state='publishing'"
            ).fetchall()
        for job in interrupted:
            self.failed(
                job, Fault("publisher_interrupted", "发布进程退出，将核对已有副本")
            )

    def authorize(self, job):
        with self.store.tx(False) as db:
            try:
                self.mirror.authorize_job(db, job)
            except Fault as exc:
                if exc.code == "unavailable":
                    raise Fault("permission_revoked", "任务授权已经撤销") from exc
                raise

    def install(self, job, local, source, target, name, *, replace=False):
        def recheck():
            self.authorize(job)
            with drive_root(
                self.settings.drive_mirror_dir, expected=job["destination"]
            ):
                pass

        install_file(
            local,
            source,
            target,
            name,
            self.settings.drive_mirror_dir,
            self.settings.drive_mirror_staging_dir,
            recheck,
            replace=replace,
        )

    def stage_source(self, job, source, output):
        extension = Path(source["name"]).suffix.lower()
        size = source["bytes"]
        if source["kind"] == "attachment":
            with self.store.tx(False) as db:
                row = db.execute(
                    "SELECT data,hash,private FROM attachments WHERE id=? AND task=? AND producing_run=?",
                    (source["attachment_id"], job["task"], job["run"]),
                ).fetchone()
            require(
                row
                and not row["private"]
                and len(row["data"]) == size
                and row["hash"] == source["sha256"] == sha(row["data"]),
                "source_changed",
                "登记的附件已变化",
            )
            head = row["data"] if extension == ".md" else row["data"][:32]
            require(
                valid_media(extension, head, size), "file_type", "附件内容与扩展名不符"
            )
            output.write(row["data"])
            return row["hash"]
        with ExitStack() as stack:
            try:
                fd = stack.enter_context(
                    opened(
                        self.settings.workspace,
                        "",
                        source["path"],
                        directory=False,
                        skip_dataless=job["run"] is not None,
                    )
                )
            except Fault as exc:
                if exc.code == "dataless":
                    raise
                raise Fault(
                    "source_changed", "源文件已更换或不再可读，请重新核对"
                ) from exc
            require(
                fingerprint(os.fstat(fd)) == source["fingerprint"],
                "source_changed",
                "源文件已变化，请重新核对",
            )
            check_media(fd, extension, size)
            result = copy_bytes(fd, output, size)
            require(
                fingerprint(os.fstat(fd)) == source["fingerprint"],
                "source_changed",
                "源文件在复制期间变动",
            )
            return result

    def register_object(self, job, position, source, checksum):
        scope = (job["task"], job["destination"])
        extension = Path(source["name"]).suffix.lower()
        basename = safe_stem(Path(source["name"]).stem)
        with self.store.tx() as db:
            row = db.execute(
                "SELECT * FROM drive_objects WHERE task=? AND destination=? AND sha256=?",
                (*scope, checksum),
            ).fetchone()
            if row is None:
                for suffix in (checksum[:16], checksum):
                    name = f"{basename}-{suffix}{extension}"
                    row = db.execute(
                        """INSERT INTO drive_objects(task,destination,sha256,name,bytes)
                           VALUES(?,?,?,?,?) ON CONFLICT(task,destination,name) DO NOTHING
                           RETURNING *""",
                        (*scope, checksum, name, source["bytes"]),
                    ).fetchone()
                    if row:
                        break
            require(
                row and row["bytes"] == source["bytes"],
                "destination_conflict",
                "原件登记冲突",
            )
            db.execute(
                "INSERT OR IGNORE INTO drive_refs VALUES(?,?,?)",
                (job["seq"], position, row["id"]),
            )
            ref = db.execute(
                "SELECT object FROM drive_refs WHERE publication=? AND position=?",
                (job["seq"], position),
            ).fetchone()
            require(
                ref["object"] == row["id"], "source_changed", "发布批次的原件已经变化"
            )
            return row

    def install_object(self, job, local, stage, target, position, source, checksum):
        obj = self.register_object(job, position, source, checksum)
        known = json.loads(obj["fingerprint"] or "null")
        name, size = obj["name"], obj["bytes"]
        actual = verify_object(target, name, size, checksum, known)
        placed = False
        if actual is None:
            try:
                self.install(job, local, stage, target, name)
            except FileExistsError:
                # A competing or interrupted installation is never overwritten.
                pass
            else:
                placed = True
            actual = verify_object(target, name, size, checksum)
        require(actual, "drive_unavailable", "Drive 原件暂不可见")
        with self.store.tx() as db:
            db.execute(
                "UPDATE drive_objects SET owned=MAX(owned,?),fingerprint=? WHERE id=?",
                (int(placed), json.dumps(actual), obj["id"]),
            )
        return {
            "name": source["name"],
            "path": f"files/{name}",
            "bytes": size,
            "sha256": checksum,
        }

    def write_index(self, job, local, target, name, data, *, replace=False):
        require(len(data) <= INDEX_BYTES, "invalid", "索引超过大小上限")
        temporary = f"{job['id']}-{name}.stage"
        with staged(local, temporary, lambda output: output.write(data)):
            self.install(job, local, temporary, target, name, replace=replace)

    def latest_sequence(self, task, data):
        if data is None:
            return 0
        marker = re.match(rb"<!-- Drive publication (\d{1,18}) -->\n", data)
        require(marker, "destination_conflict", "latest.md 已被修改")
        current = int(marker[1])
        # Reapproval can change the mount identity at the same path.
        with self.store.tx(False) as db:
            owner = db.execute(
                """SELECT latest_sha FROM drive_publications
                   WHERE task=? AND directory=? AND seq=?""",
                (task, str(self.settings.drive_mirror_dir), current),
            ).fetchone()
        require(
            owner and owner["latest_sha"] == sha(data),
            "destination_conflict",
            "latest.md 已被修改",
        )
        return current

    def update_latest(self, job, local, task_root, latest):
        with self.store.tx(False) as db:
            newest = db.execute(
                """SELECT MAX(seq) FROM drive_publications
                   WHERE task=? AND destination=? AND state='local_ready'""",
                (job["task"], job["destination"]),
            ).fetchone()[0]
        if newest and newest > job["seq"]:
            return
        existing = read_index(task_root, "latest.md")
        if existing == latest:
            return
        if self.latest_sequence(job["task"], existing) >= job["seq"]:
            return
        self.write_index(
            job, local, task_root, "latest.md", latest, replace=existing is not None
        )

    def deliver(self, job, local, drive, prepared):
        with (
            directory_at(drive, job["slug"], create=True) as task_root,
            directory_at(task_root, "files", create=True) as originals,
        ):
            files = [
                self.install_object(
                    job, local, stage, originals, position, source, checksum
                )
                for position, (stage, source, checksum) in enumerate(prepared)
            ]
            manifest = {
                "publication_id": job["id"],
                "sequence": job["seq"],
                "files": files,
            }
            encoded = (
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
            ).encode()
            relative = manifest_path(job).split("/", 1)[1]
            latest = "\n".join(
                [
                    f"<!-- Drive publication {job['seq']} -->",
                    "# 最新发布",
                    "",
                    f"发布编号 {job['id']}",
                    f"清单 {relative}",
                    "",
                    *(f"- {item['path']}" for item in files),
                    "",
                ]
            ).encode()
            with self.store.tx() as db:
                db.execute(
                    "UPDATE drive_publications SET manifest_sha=?,latest_sha=? WHERE id=?",
                    (sha(encoded), sha(latest), job["id"]),
                )
            with directory_at(
                task_root, relative.rsplit("/", 1)[0], create=True
            ) as archive:
                existing = read_index(archive, "manifest.json")
                if existing is None:
                    self.write_index(job, local, archive, "manifest.json", encoded)
                else:
                    require(
                        existing == encoded, "destination_conflict", "发布清单已被修改"
                    )
            self.update_latest(job, local, task_root, latest)

    def process(self, job):
        try:
            self.authorize(job)
            with (
                opened(self.settings.state, "", "", directory=True) as state,
                directory_at(state, "drive-stage", create=True) as local,
                ExitStack() as copies,
            ):
                prepared = []
                for position, source in enumerate(json.loads(job["sources"])):
                    stage = f"{job['id']}-{position}.stage"
                    checksum = copies.enter_context(
                        staged(
                            local,
                            stage,
                            lambda out: self.stage_source(job, source, out),
                        )
                    )
                    prepared.append((stage, source, checksum))
                self.authorize(job)
                with drive_root(
                    self.settings.drive_mirror_dir, expected=job["destination"]
                ) as drive:
                    self.deliver(job, local, drive, prepared)
            with self.store.tx() as db:
                db.execute(
                    "UPDATE drive_publications SET state='local_ready',ready_at=? WHERE id=? AND state='publishing'",
                    (time.time(), job["id"]),
                )
        except Fault as exc:
            if exc.code == "unavailable" and isinstance(exc.__cause__, OSError):
                exc = self.io_fault(exc.__cause__)
            self.failed(job, exc)
        except OSError as exc:
            self.failed(job, self.io_fault(exc))

    @staticmethod
    def io_fault(error):
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            return Fault("destination_conflict", "发布或暂存目录包含链接或非目录项")
        return Fault("drive_unavailable", "Drive 挂载或暂存不可写，请核对同步与空间")

    def run_child(self, config_path, job, lock_fd):
        child = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "bridge.drive_publisher",
                str(config_path),
                job["id"],
                str(lock_fd),
            ],
            pass_fds=(lock_fd,),
        )
        try:
            status = child.wait(timeout=PUBLICATION_TIMEOUT)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            self.failed(job, Fault("drive_timeout", "Drive 文件操作超时，稍后重试"))
            return
        except KeyboardInterrupt:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            raise
        if status:
            self.failed(job, Fault("publisher_interrupted", "发布处理进程异常退出"))

    def run(self, config_path, *, once=False):
        require(
            self.settings.drive_mirror_dir,
            "drive_disabled",
            "请先登记 drive_mirror_dir",
        )

        def stop(*_):
            raise KeyboardInterrupt()

        previous = signal.signal(signal.SIGTERM, stop)
        try:
            with publisher_lock(self.settings) as lock:
                self.recover()
                while True:
                    if job := self.claim():
                        self.run_child(config_path, job, lock)
                    if once:
                        return (
                            self.mirror.status(OWNER, job["task"], job["id"])
                            if job
                            else {"state": "idle"}
                        )
                    if not job:
                        time.sleep(2)
        except KeyboardInterrupt:
            return None
        finally:
            signal.signal(signal.SIGTERM, previous)

    def prune(self, actor, task, confirm):
        require(actor == OWNER, "unavailable", "仅本机所有者可清理 Drive 归档")
        with publisher_lock(self.settings):
            with self.store.tx(False) as db:
                plan = self.mirror.prune_plan(db, actor, task)
            require(plan["confirmation"] == confirm, "stale_prune", "请刷新清理预览")
            if not plan["publications"]:
                return {"pruned": 0, "files_removed": 0}
            items = plan["publications"] + plan["objects"]
            with drive_root(
                self.settings.drive_mirror_dir, expected=plan["destination"]
            ) as drive:
                with directory_at(drive, plan["slug"]) as task_root:
                    latest = self.latest_sequence(
                        plan["task_id"],
                        read_index(task_root, "latest.md"),
                    )
                require(
                    all(p["sequence"] != latest for p in plan["publications"]),
                    "stale_prune",
                    "latest.md 仍引用待清理的版本",
                )
                for item in items:
                    self.check_known(drive, item)
                with self.store.tx() as db:
                    require(
                        self.mirror.prune_plan(db, actor, task)["confirmation"]
                        == confirm,
                        "stale_prune",
                        "归档或固定状态已变化，请刷新清理预览",
                    )
                    db.executemany(
                        "UPDATE drive_publications SET state='pruning' WHERE seq=?",
                        [(p["sequence"],) for p in plan["publications"]],
                    )
                for item in items:
                    self.check_known(drive, item, remove=True)
                for publication in plan["publications"]:
                    group, folder, _ = publication["path"].rsplit("/", 2)
                    with suppress(FileNotFoundError), directory_at(drive, group) as fd:
                        try:
                            os.rmdir(folder, dir_fd=fd)
                        except OSError as exc:
                            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                                raise
            with self.store.tx() as db:
                for publication in plan["publications"]:
                    seq = publication["sequence"]
                    db.execute("DELETE FROM drive_refs WHERE publication=?", (seq,))
                    db.execute(
                        "UPDATE drive_publications SET state='pruned' WHERE seq=?",
                        (seq,),
                    )
                db.executemany(
                    "DELETE FROM drive_objects WHERE id=?",
                    [(obj["id"],) for obj in plan["objects"]],
                )
            return {
                "pruned": len(plan["publications"]),
                "files_removed": len(plan["objects"]),
            }

    @staticmethod
    def check_known(root, item, *, remove=False):
        parent, name = item["path"].rsplit("/", 1)
        with suppress(FileNotFoundError):
            with directory_at(root, parent) as fd:
                if "bytes" in item:
                    exists = verify_object(
                        fd,
                        name,
                        item["bytes"],
                        item["sha256"],
                        json.loads(item["fingerprint"] or "null"),
                    )
                else:
                    data = read_index(fd, name)
                    require(
                        data is None or sha(data) == item["sha256"],
                        "destination_conflict",
                        "清理范围内的发布清单已被修改",
                    )
                    exists = data is not None
                if remove and exists:
                    os.unlink(name, dir_fd=fd)


def transfer(config_path, ident, lock_fd):
    settings = Settings.load(config_path)
    with opened(settings.state, "", "", directory=True) as parent:
        expected = os.stat(LOCK_NAME, dir_fd=parent, follow_symlinks=False)
        arrived = os.fstat(lock_fd)
        require(
            regular(expected)
            and (expected.st_dev, expected.st_ino) == (arrived.st_dev, arrived.st_ino),
            "publisher_lock",
            "发布处理进程需要继承进程锁",
        )
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    store = Store(settings)
    with store.tx(False) as db:
        job = db.execute(
            "SELECT * FROM drive_publications WHERE id=? AND state='publishing'",
            (ident,),
        ).fetchone()
    require(job, "unavailable", "发布状态已改变")
    DrivePublisher(store).process(dict(job))


if __name__ == "__main__":
    try:
        transfer(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
    except (Fault, OSError, sqlite3.Error) as exc:
        print(
            f"Drive transfer failed: {getattr(exc, 'code', type(exc).__name__)}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
