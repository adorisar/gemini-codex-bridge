"""Short SQLite transactions. One database belongs to one execution profile and workspace."""

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .codex_models import (
    DEFAULT_EFFORT,
    normalize_codex_model,
    normalize_reasoning_effort,
)
from .config import _folded_path, match_workspace, paths_overlap, resolve_workspace_arg
from .domain import ACTIVE, DESKTOP_QUEUE, OWNER, TRANSITIONS, Fault, digest, require
from .worktree import LIVE_STATES, canonical_directory

SCHEMA = """
CREATE TABLE meta(workspace TEXT, profile TEXT, executor TEXT);
CREATE TABLE tasks(id TEXT PRIMARY KEY, name TEXT NOT NULL, owner TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, plan INTEGER NOT NULL DEFAULT 0,
 binding INTEGER NOT NULL DEFAULT 0, phase TEXT NOT NULL DEFAULT 'planning');
CREATE TABLE grants(task TEXT REFERENCES tasks(id), actor TEXT, permission TEXT,
 PRIMARY KEY(task,actor,permission));
CREATE TABLE grant_versions(task TEXT,actor TEXT,generation INTEGER NOT NULL,PRIMARY KEY(task,actor));
CREATE TABLE transitions(old TEXT,new TEXT,PRIMARY KEY(old,new));
CREATE TABLE checkpoints(task TEXT REFERENCES tasks(id), revision INTEGER, body TEXT,
 PRIMARY KEY(task,revision));
CREATE TABLE plans(task TEXT REFERENCES tasks(id), version INTEGER, body TEXT, hash TEXT, required_memory TEXT NOT NULL,
 PRIMARY KEY(task,version));
CREATE TABLE threads(id TEXT PRIMARY KEY, task TEXT REFERENCES tasks(id));
CREATE TABLE bindings(task TEXT REFERENCES tasks(id), version INTEGER, thread TEXT REFERENCES threads(id),
 private INTEGER NOT NULL, PRIMARY KEY(task,version));
CREATE TABLE runs(id TEXT PRIMARY KEY, task TEXT REFERENCES tasks(id), plan INTEGER, binding INTEGER, requested_binding INTEGER NOT NULL,
 thread TEXT NOT NULL, private INTEGER NOT NULL, turn TEXT, actor TEXT NOT NULL, state TEXT NOT NULL,
 parent TEXT UNIQUE REFERENCES runs(id), intent TEXT NOT NULL DEFAULT 'none',
 cancel INTEGER NOT NULL DEFAULT 0, error TEXT, action TEXT, report TEXT,
 attempts INTEGER NOT NULL DEFAULT 0, eligible REAL NOT NULL DEFAULT 0, retry_at REAL);
CREATE UNIQUE INDEX first_dispatch ON runs(task,plan) WHERE parent IS NULL;
CREATE UNIQUE INDEX one_active_run ON runs((1))
 WHERE state IN ('dispatching','running','waiting_input','uncertain','cancelling');
CREATE INDEX runnable ON runs(state,eligible);
CREATE TABLE events(seq INTEGER PRIMARY KEY, task TEXT, run TEXT, kind TEXT, detail TEXT,
 at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')));
CREATE TABLE questions(id TEXT PRIMARY KEY, run TEXT REFERENCES runs(id), session TEXT, rpc TEXT,
 questions TEXT NOT NULL, answer TEXT, state TEXT NOT NULL);
CREATE TABLE attachments(id TEXT PRIMARY KEY, task TEXT REFERENCES tasks(id), name TEXT, mime TEXT, hash TEXT, data BLOB);
CREATE TABLE decisions(id TEXT PRIMARY KEY, task TEXT REFERENCES tasks(id), body TEXT NOT NULL,
 receipt TEXT, UNIQUE(task,id));
CREATE TABLE receipts(actor TEXT, key TEXT, fingerprint TEXT, result TEXT,
 PRIMARY KEY(actor,key));
PRAGMA user_version=1;
"""

DRIVE_SCHEMA = """
CREATE TABLE drive_policies(
 task TEXT PRIMARY KEY REFERENCES tasks(id), mode TEXT NOT NULL CHECK(mode IN ('off','manual','auto')),
 revision INTEGER NOT NULL, slug TEXT NOT NULL UNIQUE, roots TEXT NOT NULL,
 directory TEXT NOT NULL, destination TEXT NOT NULL
);
CREATE TABLE drive_publications(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
 task TEXT NOT NULL REFERENCES tasks(id), run TEXT UNIQUE REFERENCES runs(id),
 binding INTEGER NOT NULL, actor TEXT NOT NULL, grant_generation INTEGER NOT NULL,
 private INTEGER NOT NULL, policy_revision INTEGER NOT NULL,
 directory TEXT NOT NULL, destination TEXT NOT NULL, slug TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN (
   'pending','publishing','retry_wait','local_ready','failed','skipped','pruning','pruned')),
 sources TEXT NOT NULL, skipped TEXT NOT NULL, index_truncated INTEGER NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL, ready_at REAL,
 pinned INTEGER NOT NULL DEFAULT 0, error TEXT, action TEXT,
 manifest_sha TEXT, latest_sha TEXT
);
CREATE INDEX drive_queue ON drive_publications(state,retry_at,seq);
CREATE INDEX drive_retention ON drive_publications(task,destination,state,seq);
CREATE TABLE drive_objects(
 id INTEGER PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), destination TEXT NOT NULL,
 sha256 TEXT NOT NULL, name TEXT NOT NULL, bytes INTEGER NOT NULL,
 owned INTEGER NOT NULL DEFAULT 0, fingerprint TEXT,
 UNIQUE(task,destination,sha256), UNIQUE(task,destination,name)
);
CREATE TABLE drive_refs(
 publication INTEGER NOT NULL REFERENCES drive_publications(seq),
 position INTEGER NOT NULL, object INTEGER NOT NULL REFERENCES drive_objects(id),
 PRIMARY KEY(publication,position)
);
CREATE INDEX drive_object_refs ON drive_refs(object);
"""

PROJECT_SCHEMA = """
CREATE TABLE projects(
 id TEXT PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT '', memory_tag TEXT NOT NULL DEFAULT '',
 key_docs TEXT NOT NULL DEFAULT '[]',
 created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE project_links(
 id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('task','codex','agy','gemini')), target_id TEXT NOT NULL,
 label TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
 sort_order INTEGER NOT NULL DEFAULT 0,
 created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 UNIQUE(project,kind,target_id)
);
CREATE INDEX project_link_order ON project_links(project,sort_order,created_at,id);
"""


# Both expressions expect a tasks row aliased as t.
CAN_DELETE = """(t.phase='planning' AND t.worktree_state IN ('','removed')
    AND NOT EXISTS (SELECT 1 FROM runs WHERE task=t.id)
    AND NOT EXISTS (SELECT 1 FROM tasks c WHERE c.parent_task=t.id))"""
LAST_ACTIVITY = "(SELECT max(at) FROM events WHERE task=t.id)"


def uid():
    return str(uuid4())


def absolute_workspace_path(value):
    require(
        isinstance(value, (str, Path)) and "\x00" not in str(value),
        "invalid",
        "请输入工作区的绝对目录路径",
    )
    path = Path(value)
    require(path.is_absolute(), "invalid", "请输入工作区的绝对目录路径")
    try:
        str(path).encode()
    except UnicodeError as exc:
        raise Fault("invalid", "目录路径包含无效字符") from exc
    return path


class Store:
    def __init__(self, settings):
        self.settings = settings
        settings.state.mkdir(parents=True, mode=0o700, exist_ok=True)
        if (
            settings.state.stat().st_uid != os.getuid()
            or settings.state.stat().st_mode & 0o077
        ):
            raise ValueError(
                "State directory must be private to the current user (mode 0700)."
            )
        self.path = settings.state / "state.sqlite"
        with self.tx() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            require(0 <= version <= 17, "schema", "数据库版本不兼容")
            if not version:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.executemany(
                    "INSERT INTO transitions VALUES(?,?)",
                    [
                        (old, new)
                        for old, allowed in TRANSITIONS.items()
                        for new in allowed
                    ],
                )
                db.execute("""CREATE TRIGGER legal_run_transition BEFORE UPDATE OF state ON runs
                     WHEN OLD.state != NEW.state AND NOT EXISTS
                     (SELECT 1 FROM transitions WHERE old=OLD.state AND new=NEW.state)
                     BEGIN SELECT RAISE(ABORT,'illegal run transition'); END""")
                db.execute("INSERT INTO meta VALUES(?,?,?)", self.identity)
            if version < 2:
                db.execute(
                    "ALTER TABLE plans ADD COLUMN assets TEXT NOT NULL DEFAULT '{}'"
                )
                db.execute(
                    "ALTER TABLE attachments ADD COLUMN source_ids TEXT NOT NULL DEFAULT '[]'"
                )
                db.execute(
                    "ALTER TABLE attachments ADD COLUMN producing_run TEXT REFERENCES runs(id)"
                )
                db.execute(
                    "ALTER TABLE attachments ADD COLUMN private INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("PRAGMA user_version=2")
            if version < 3:
                db.execute("ALTER TABLE runs ADD COLUMN workspace_before BLOB")
                db.execute("CREATE INDEX task_events ON events(task,seq)")
                db.execute(
                    "CREATE TABLE event_key(id INTEGER PRIMARY KEY CHECK(id=1), hash BLOB NOT NULL)"
                )
                db.execute("PRAGMA user_version=3")
            if version < 4:
                for statement in DRIVE_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=4")
            if version < 5:
                db.execute("CREATE INDEX run_events ON events(run,seq)")
                db.execute(
                    """CREATE TABLE run_notification_cursor(
                       id INTEGER PRIMARY KEY CHECK(id=1), seq INTEGER NOT NULL)"""
                )
                db.execute("PRAGMA user_version=5")
            if version < 6:
                for table in ("tasks", "bindings", "runs"):
                    db.execute(
                        f"ALTER TABLE {table} ADD COLUMN executor TEXT NOT NULL DEFAULT 'codex' "
                        "CHECK(executor IN ('codex','agy'))"
                    )
                db.execute(
                    "ALTER TABLE questions ADD COLUMN kind TEXT NOT NULL DEFAULT 'codex_input'"
                )
                db.execute("ALTER TABLE questions ADD COLUMN expires_at REAL")
                db.execute("PRAGMA user_version=6")
            if version < 7:
                db.execute(
                    "ALTER TABLE runs ADD COLUMN delivery TEXT NOT NULL DEFAULT 'sandbox' "
                    "CHECK(delivery IN ('sandbox','desktop_queue'))"
                )
                db.execute("PRAGMA user_version=7")
            if version < 8:
                db.execute(
                    "ALTER TABLE runs ADD COLUMN workspace_overlap INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("DROP INDEX one_active_run")
                db.execute(
                    f"CREATE UNIQUE INDEX active_run_task ON runs(task) WHERE state IN {ACTIVE}"
                )
                db.execute(
                    f"CREATE UNIQUE INDEX active_run_thread ON runs(thread) "
                    f"WHERE thread!='' AND state IN {ACTIVE}"
                )
                db.execute("PRAGMA user_version=8")
            if version < 9:
                for statement in PROJECT_SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
                db.execute("PRAGMA user_version=9")
            if version < 10:
                db.execute(
                    """CREATE TABLE custom_workspaces(
                       path TEXT PRIMARY KEY,
                       created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))"""
                )
                db.execute("PRAGMA user_version=10")
            if version < 11:
                db.execute(
                    "ALTER TABLE tasks ADD COLUMN workspace TEXT NOT NULL DEFAULT ''"
                )
                db.execute("PRAGMA user_version=11")
            if version < 12:
                db.execute(
                    "ALTER TABLE tasks ADD COLUMN desktop_queue_opt_out INTEGER NOT NULL DEFAULT 0"
                )
                db.execute(
                    """CREATE TABLE desktop_queue_defaults(
                       task TEXT REFERENCES tasks(id) ON DELETE CASCADE,
                       actor TEXT NOT NULL, PRIMARY KEY(task,actor))"""
                )
                db.execute("PRAGMA user_version=12")
            # Existing v12 stores may predate the optional session metadata.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            if version < 13:
                for field in ("path", "branch", "base", "state"):
                    column = f"worktree_{field}"
                    if column not in columns:
                        db.execute(
                            f"ALTER TABLE tasks ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                        )
                db.execute("PRAGMA user_version=13")
            if version < 14:
                if "auto_archive" not in columns:
                    db.execute(
                        "ALTER TABLE tasks ADD COLUMN auto_archive INTEGER NOT NULL DEFAULT 0"
                    )
                db.execute("""CREATE TABLE IF NOT EXISTS thread_archive_leases(
                    task TEXT PRIMARY KEY REFERENCES tasks(id), token TEXT NOT NULL,
                    expires REAL NOT NULL)""")
                db.execute("PRAGMA user_version=14")
            if version < 15:
                db.execute("""CREATE TABLE IF NOT EXISTS workspace_modes(
                    path TEXT PRIMARY KEY, mode TEXT NOT NULL CHECK(mode IN ('ro','rw')))""")
                db.execute("PRAGMA user_version=15")
            if version < 16:
                for column, definition in (
                    ("archived", "INTEGER NOT NULL DEFAULT 0"),
                    ("archived_at", "TEXT NOT NULL DEFAULT ''"),
                    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
                ):
                    if column not in columns:
                        db.execute(
                            f"ALTER TABLE tasks ADD COLUMN {column} {definition}"
                        )
                if "pinned" not in {
                    r["name"] for r in db.execute("PRAGMA table_info(projects)")
                }:
                    db.execute(
                        "ALTER TABLE projects ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"
                    )
                db.execute("PRAGMA user_version=16")
            if version < 17:
                db.execute("""CREATE TABLE IF NOT EXISTS runtime_settings(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
                for table in ("tasks", "runs"):
                    existing = {
                        row["name"] for row in db.execute(f"PRAGMA table_info({table})")
                    }
                    for column in ("model", "reasoning_effort"):
                        if column not in existing:
                            db.execute(
                                f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                            )
                db.execute("PRAGMA user_version=17")
            for column, definition in (
                ("parent_task", "TEXT NOT NULL DEFAULT ''"),
                (
                    "session_role",
                    "TEXT NOT NULL DEFAULT 'main' CHECK(session_role IN ('main','subagent'))",
                ),
                ("session_name", "TEXT NOT NULL DEFAULT ''"),
                ("source_chat", "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {column} {definition}")
            if settings.macos_notifications:
                db.execute(
                    """INSERT OR IGNORE INTO run_notification_cursor
                       SELECT 1, COALESCE(MAX(seq),0) FROM events"""
                )
            require(
                tuple(db.execute("SELECT * FROM meta").fetchone()) == self.identity,
                "profile_mismatch",
                "请使用原工作区、执行实例和配置",
            )

    @property
    def identity(self):
        s = self.settings
        return str(s.workspace), s.profile, digest(s.codex)

    def codex_defaults(self, db=None):
        if db is None:
            with self.tx(False) as db:
                return self.codex_defaults(db)
        live = dict(
            db.execute(
                "SELECT key,value FROM runtime_settings WHERE key IN ('default_codex_model','default_codex_reasoning_effort')"
            )
        )
        return {
            "model": live.get("default_codex_model", self.settings.default_codex_model),
            "reasoning_effort": live.get(
                "default_codex_reasoning_effort",
                self.settings.default_codex_reasoning_effort,
            )
            or DEFAULT_EFFORT,
        }

    def set_codex_defaults(self, model, reasoning_effort):
        model = normalize_codex_model(model)
        effort = normalize_reasoning_effort(reasoning_effort)
        require(model and effort, "invalid", "请选择默认模型和推理强度")
        with self.tx() as db:
            db.executemany(
                """INSERT INTO runtime_settings(key,value) VALUES(?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                [
                    ("default_codex_model", model),
                    ("default_codex_reasoning_effort", effort),
                ],
            )
            return self.codex_defaults(db)

    def _workspace_sources(self, db):
        sources = {root: "config" for root in self.settings.workspaces}
        sources[self.settings.workspace] = "primary"
        for row in db.execute("SELECT path FROM custom_workspaces ORDER BY path"):
            sources.setdefault(Path(row["path"]), "custom")
        for row in db.execute(
            "SELECT worktree_path FROM tasks WHERE worktree_state IN (?,?) ORDER BY worktree_path",
            LIVE_STATES,
        ):
            path = Path(row["worktree_path"])
            if canonical_directory(path):
                sources.setdefault(path, "worktree")
        return sources

    def worktree_repository(self, workspace):
        with self.tx(False) as db:
            row = db.execute(
                "SELECT workspace FROM tasks WHERE worktree_path=? AND worktree_state IN (?,?)",
                (str(workspace), *LIVE_STATES),
            ).fetchone()
        return Path(row["workspace"]) if row else None

    @property
    def workspaces(self):
        with self.tx(False) as db:
            return tuple(self._workspace_sources(db))

    def match_workspace(self, path, *, db=None):
        roots = self.workspaces if db is None else self._workspace_sources(db)
        return match_workspace(roots, path)

    def resolve_workspace_arg(self, workspace, *, db=None):
        if workspace in (None, ""):
            return self.settings.workspace
        roots = self.workspaces if db is None else self._workspace_sources(db)
        return resolve_workspace_arg(roots, workspace)

    def workspace_mode(self, path, *, db=None):
        if db is None:
            with self.tx(False) as db:
                return self.workspace_mode(path, db=db)
        row = db.execute(
            "SELECT mode FROM workspace_modes WHERE path=?", (str(path),)
        ).fetchone()
        return row["mode"] if row else "rw"

    def set_workspace_mode(self, path, mode):
        path = absolute_workspace_path(path)
        require(mode in ("ro", "rw"), "invalid", "请选择读写或只读")
        with self.tx() as db:
            source = self._workspace_sources(db).get(path)
            require(source, "unavailable", "请选择已登记的工作区")
            db.execute(
                "INSERT INTO workspace_modes VALUES(?,?) ON CONFLICT(path) DO UPDATE SET mode=excluded.mode",
                (str(path), mode),
            )
            return self._workspace_entry(db, path, source)

    def require_writable_workspace(self, path, *, db=None, recursive=False):
        if db is None:
            with self.tx(False) as db:
                return self.require_writable_workspace(path, db=db, recursive=recursive)
        path = absolute_workspace_path(path)
        root = self.match_workspace(path, db=db)
        require(root, "unavailable", "请选择已登记的工作区")
        targets = [_folded_path(path)]
        for row in db.execute(
            "SELECT workspace,worktree_path FROM tasks WHERE worktree_state IN (?,?)",
            LIVE_STATES,
        ):
            tree = _folded_path(row["worktree_path"])
            if targets[0].is_relative_to(tree):
                targets.append(
                    _folded_path(row["workspace"]) / targets[0].relative_to(tree)
                )
        self._check_readonly_paths(db, targets, recursive)

    def require_writable_worktree(self, db, repo, checkout):
        self.require_writable_workspace(repo, db=db, recursive=True)
        # Creation and post-merge cleanup can target a managed checkout outside
        # the registered roots. Its containing folders can still be read-only.
        self._check_readonly_paths(db, [_folded_path(checkout)], recursive=True)

    @staticmethod
    def _check_readonly_paths(db, targets, recursive):
        for row in db.execute("SELECT path FROM workspace_modes WHERE mode='ro'"):
            readonly = _folded_path(row[0])
            require(
                not any(
                    target.is_relative_to(readonly)
                    or (recursive and readonly.is_relative_to(target))
                    for target in targets
                ),
                "workspace_read_only",
                "工作区已设为只读",
            )

    def workspace_entries(self):
        with self.tx(False) as db:
            return [
                self._workspace_entry(db, path, source)
                for path, source in self._workspace_sources(db).items()
            ]

    def _workspace_entry(self, db, path, source):
        return {
            "path": str(path),
            "source": source,
            "removable": source == "custom",
            "mode": self.workspace_mode(path, db=db),
        }

    def validate_custom_workspace(self, value):
        path = absolute_workspace_path(value)
        try:
            path = path.resolve(strict=True)
            str(path).encode()
            exists = path.is_dir()
        except (OSError, RuntimeError, ValueError) as exc:
            raise Fault("invalid", "工作区必须是已存在的目录") from exc
        require(exists, "invalid", "工作区必须是已存在的目录")
        require(path != Path(path.anchor), "invalid", "根目录不可登记为工作区")
        settings = self.settings
        require(
            not paths_overlap(path, settings.state),
            "invalid",
            "工作区须与私有状态目录分离",
        )
        require(
            not settings.codex_desktop_cli
            or not _folded_path(settings.codex_desktop_cli).is_relative_to(
                _folded_path(path)
            ),
            "invalid",
            "工作区不可包含配置的 Codex 桌面 CLI",
        )
        require(
            not any(
                directory and paths_overlap(path, directory)
                for directory in (
                    settings.drive_mirror_dir,
                    settings.drive_mirror_staging_dir,
                )
            ),
            "invalid",
            "工作区须与 Drive 同步目录分离",
        )
        return path

    def add_workspace(self, value):
        path = self.validate_custom_workspace(value)
        require(
            path not in self.settings.workspaces, "conflict", "该目录已在配置文件登记"
        )
        with self.tx() as db:
            db.execute(
                "INSERT INTO custom_workspaces(path) VALUES(?) ON CONFLICT(path) DO NOTHING",
                (str(path),),
            )
            return self._workspace_entry(db, path, "custom")

    def remove_workspace(self, value):
        # An entry remains removable after its directory is renamed or deleted.
        path = absolute_workspace_path(value)
        require(
            path not in self.settings.workspaces,
            "conflict",
            "配置文件登记的工作区不可移除",
        )
        with self.tx() as db:
            removed = db.execute(
                "DELETE FROM custom_workspaces WHERE path=?", (str(path),)
            )
            db.execute("DELETE FROM workspace_modes WHERE path=?", (str(path),))
            require(removed.rowcount, "unavailable", "找不到该自定义工作区")

    @contextmanager
    def tx(self, write=True):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def task(db, actor, task, permission="read"):
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
        allowed = row and (
            (
                permission != DESKTOP_QUEUE
                and (
                    actor == OWNER
                    or (actor == row["owner"] and permission != "private_history")
                )
            )
            or db.execute(
                "SELECT 1 FROM grants WHERE task=? AND actor=? AND permission=?",
                (task, actor, permission),
            ).fetchone()
        )
        require(allowed, "unavailable", "任务不可访问")
        return row

    def set_task_archived(self, db, task_id, archived: bool):
        self.task(db, OWNER, task_id)
        require(type(archived) is bool, "invalid", "archived 须为布尔值")
        if db.execute(
            """UPDATE tasks SET archived=?,
               archived_at=CASE WHEN ? THEN strftime('%Y-%m-%dT%H:%M:%fZ','now') ELSE '' END
               WHERE id=? AND archived!=?""",
            (archived, archived, task_id, archived),
        ).rowcount:
            self.event(
                db, task_id, None, "task_archived" if archived else "task_restored"
            )
        return {"task_id": task_id, "archived": archived}

    def set_task_pinned(self, db, task_id, pinned: bool):
        self.task(db, OWNER, task_id)
        require(type(pinned) is bool, "invalid", "pinned 须为布尔值")
        if db.execute(
            "UPDATE tasks SET pinned=? WHERE id=? AND pinned!=?",
            (pinned, task_id, pinned),
        ).rowcount:
            self.event(db, task_id, None, "task_pinned" if pinned else "task_unpinned")
        return {"task_id": task_id, "pinned": pinned}

    def set_project_pinned(self, db, project_id, pinned: bool):
        require(type(pinned) is bool, "invalid", "pinned 须为布尔值")
        updated = db.execute(
            """UPDATE projects SET pinned=?, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
               WHERE id=?""",
            (pinned, project_id),
        )
        require(updated.rowcount, "unavailable", "项目不可访问")
        return {"project_id": project_id, "pinned": pinned}

    def delete_draft_task(self, db, task_id):
        self.task(db, OWNER, task_id)
        require(
            db.execute(
                f"SELECT {CAN_DELETE} FROM tasks t WHERE t.id=?", (task_id,)
            ).fetchone()[0],
            "conflict",
            "仅可删除未执行过的空草稿任务",
        )
        db.execute(
            "DELETE FROM project_links WHERE kind='task' AND target_id=?", (task_id,)
        )
        db.execute(
            """DELETE FROM drive_refs WHERE publication IN
                      (SELECT seq FROM drive_publications WHERE task=?)""",
            (task_id,),
        )
        for table in (
            "drive_publications",
            "drive_objects",
            "drive_policies",
            "grants",
            "grant_versions",
            "thread_archive_leases",
            "bindings",
            "threads",
            "checkpoints",
            "plans",
            "attachments",
            "decisions",
            "events",
        ):
            db.execute(f"DELETE FROM {table} WHERE task=?", (task_id,))
        db.execute("DELETE FROM tasks WHERE id=?", (task_id,))

    def desktop_queue_actors(self, task, defaults):
        settings = self.settings
        if not settings.oauth:
            owner = OWNER
        elif task["owner"] != OWNER:
            owner = task["owner"]
        elif web_owner := settings.web_owner:
            owner = web_owner
        else:
            creators = {
                actor
                for actor in settings.oauth.get("creators", [])
                if isinstance(actor, str) and actor and actor != OWNER
            }
            owner = next(iter(creators)) if len(creators) == 1 else None
        actors = dict.fromkeys([owner, *sorted(defaults)])
        actors.pop(None, None)
        return list(actors)

    def read_target(self, db, actor, reference):
        """Resolve a task ID or the exact current thread binding, for reads only."""
        prefix = "codex://threads/"
        if (
            not reference.startswith(prefix)
            and db.execute("SELECT 1 FROM tasks WHERE id=?", (reference,)).fetchone()
        ):
            return self.task(db, actor, reference)
        binding = db.execute(
            """SELECT b.task FROM threads th JOIN tasks t ON t.id=th.task
               JOIN bindings b ON b.task=t.id AND b.version=t.binding AND b.thread=th.id
               WHERE th.id=? AND (b.executor='codex' OR NOT ?)""",
            (reference.removeprefix(prefix), reference.startswith(prefix)),
        ).fetchone()
        require(binding, "unavailable", "任务不可访问")
        return self.task(db, actor, binding["task"])

    @staticmethod
    def event(db, task, run, kind, detail=""):
        db.execute(
            "INSERT INTO events(task,run,kind,detail) VALUES(?,?,?,?)",
            (task, run, kind, detail),
        )

    @staticmethod
    def once(db, actor, key, operation, payload, effect):
        require(
            isinstance(key, str) and 0 < len(key) <= 128, "invalid", "需要稳定的请求键"
        )
        signature = digest([operation, payload])
        row = db.execute(
            "SELECT * FROM receipts WHERE actor=? AND key=?", (actor, key)
        ).fetchone()
        if row:
            require(
                row["fingerprint"] == signature,
                "key_conflict",
                "该请求键已用于另一份输入",
            )
            return json.loads(row["result"])
        result = effect()
        db.execute(
            "INSERT INTO receipts VALUES(?,?,?,?)",
            (actor, key, signature, json.dumps(result)),
        )
        return result
