import json
import os
import plistlib
import selectors
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from PIL import Image
from test_workflow import restore_v11_schema

from bridge.config import Settings
from bridge.domain import OWNER
from bridge.projects import Projects
from bridge.store import Store, uid
from bridge.tasks import Tasks

BUILDER = Path(__file__).resolve().parents[1] / "native/build_apps.py"
DEFAULT_APP = "Gemini Codex Bridge"
CUSTOM_APP = "Custom Bridge 测试"
APPS = {
    DEFAULT_APP: ("gemini-codex-bridge-app", "io.github.adorisar.gemini-codex-bridge"),
    CUSTOM_APP: ("custom-bridge", "com.example.custom-bridge"),
}
FIXTURE = """
import json
import os
import signal
import sys

case = os.environ.get("MCP_LAUNCHER_FIXTURE", "stdio")
if case == "signals":
    def stop(signum, _frame):
        print("child stopped with " + str(signum), file=sys.stderr, flush=True)
        raise SystemExit(23)
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    print(json.dumps({"parent": os.getppid(), "pid": os.getpid()}), flush=True)
    sys.stdin.buffer.read()
    raise SystemExit(90)
if case == "closed-stream":
    os.close(1)
    sys.stdin.buffer.read()
    raise SystemExit(0)
if case == "signaled":
    os.kill(os.getpid(), signal.SIGTERM)
print(json.dumps([sys.argv[1:], sys.dont_write_bytecode]), file=sys.stderr)
sys.stdout.buffer.write(sys.stdin.buffer.read())
raise SystemExit(29)
"""


@unittest.skipUnless(sys.platform == "darwin", "builds real macOS applications")
class NativeApps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="本机 MCP app 'fixture' ")
        cls.addClassCleanup(scratch.cleanup)
        root = Path(scratch.name)
        cls.dest = root / "Applications"
        script = root / "test MCP server.py"
        script.write_text(FIXTURE)
        bridge = root / "bridge fixture"
        command = shlex.join((sys.executable, "-B", str(script)))
        bridge.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
        bridge.chmod(0o700)
        cls.build_command = [
            sys.executable,
            str(BUILDER),
            "--dest",
            str(cls.dest),
            "--bridge-executable",
            str(bridge),
        ]
        executable, identifier = APPS[CUSTOM_APP]
        custom_icon = root / "custom-icon.icns"
        custom_icon.write_bytes(
            (BUILDER.parent / "icons/gemini-codex-bridge.icns").read_bytes()
        )
        cls.build_paths = []
        for overrides in (
            [],
            [
                "--app-name",
                CUSTOM_APP,
                "--executable",
                executable,
                "--bundle-id",
                identifier,
                "--icon",
                str(custom_icon),
            ],
        ):
            build = subprocess.run(
                [*cls.build_command, *overrides],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if build.returncode:
                raise RuntimeError(f"Could not build fixture app:\n{build.stderr}")
            cls.build_paths.append(Path(build.stdout.strip()))
            if set(cls.dest.iterdir()) != set(cls.build_paths):
                raise RuntimeError("Each invocation must build only the selected app")

    def launch_command(self, app, *args):
        return [self.dest / f"{app}.app/Contents/MacOS" / APPS[app][0], *args]

    @staticmethod
    def fixture_env(case):
        return {**os.environ, "MCP_LAUNCHER_FIXTURE": case}

    def stream_ready(self, stream):
        with selectors.DefaultSelector() as selector:
            selector.register(stream, selectors.EVENT_READ)
            self.assertTrue(selector.select(8), "fixture pipe did not become ready")

    def menu_fixture(self, *, port=None):
        scratch = tempfile.TemporaryDirectory(prefix="菜单栏 #?% 'fixture' ")
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        workspace = root / "workspace"
        workspace.mkdir()
        store = Store(Settings(workspace, root / "local state"))
        config = root / "menu config.toml"
        lines = [
            "workspace = " + json.dumps(str(workspace), ensure_ascii=False),
            "state = " + json.dumps(str(store.settings.state), ensure_ascii=False),
        ]
        if port is not None:
            lines.append(f"port = {port:_}")
        lines.extend(("[oauth]", "state = 'irrelevant nested setting'"))
        config.write_text("\n".join(lines))
        return config, store

    @staticmethod
    def add_run(
        store, state, *, name=None, summary=None, action=None, task=None, plan=1
    ):
        task_id, run_id = task or uid(), uid()
        report = json.dumps({"summary": summary}) if summary else None
        with store.tx() as db:
            if task is None:
                db.execute(
                    "INSERT INTO tasks(id,name,owner) VALUES(?,?,?)",
                    (task_id, name or f"检查任务 · {state}", OWNER),
                )
            db.execute(
                """INSERT INTO runs(id,task,plan,binding,requested_binding,thread,
                   private,actor,state,report,action) VALUES(?,?,?,0,0,'',0,?,?,?,?)""",
                (run_id, task_id, plan, OWNER, state, report, action),
            )
            store.event(db, task_id, run_id, state)
            seq = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        return run_id, seq

    def menu_snapshot(self, config, *args, codex_home=None):
        result = subprocess.run(
            self.launch_command(
                DEFAULT_APP, "--menubar-snapshot", "--config", str(config), *args
            ),
            capture_output=True,
            text=True,
            timeout=8,
            env={**os.environ, "CODEX_HOME": str(codex_home)} if codex_home else None,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_builds_default_and_custom_signed_mach_o_apps(self):
        self.assertEqual(set(self.build_paths), {self.dest / f"{n}.app" for n in APPS})
        for name, (binary, identifier) in APPS.items():
            with self.subTest(app=name):
                bundle = self.dest / f"{name}.app"
                info = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
                self.assertEqual(info["CFBundleDisplayName"], name)
                self.assertEqual(info["CFBundleName"], name)
                self.assertEqual(info["CFBundleIdentifier"], identifier)
                self.assertEqual(info["CFBundleExecutable"], binary)
                self.assertEqual(info["CFBundleIconFile"], "AppIcon")
                icon = (bundle / "Contents/Resources/AppIcon.icns").read_bytes()
                self.assertEqual(icon[:4], b"icns")
                self.assertEqual(int.from_bytes(icon[4:8], "big"), len(icon))
                self.assertEqual(
                    icon,
                    (BUILDER.parent / "icons/gemini-codex-bridge.icns").read_bytes(),
                )
                self.assertEqual(info["CFBundlePackageType"], "APPL")
                self.assertIs(info["LSUIElement"], True)
                self.assertTrue(info["NSFileProviderDomainUsageDescription"])
                self.assertIn(
                    "Mach-O",
                    subprocess.check_output(
                        ["/usr/bin/file", "-b", bundle / "Contents/MacOS" / binary],
                        text=True,
                    ),
                )
                subprocess.run(
                    ["/usr/bin/codesign", "--verify", "--strict", bundle],
                    check=True,
                    capture_output=True,
                )
                report = subprocess.run(
                    ["/usr/bin/codesign", "--display", "--verbose=4", bundle],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stderr
                self.assertIn(f"Identifier={identifier}", report)
                self.assertIn("Signature=adhoc", report)

    def test_bundle_icons_decode_all_requested_sizes(self):
        with tempfile.TemporaryDirectory(prefix="mcp-app-icon-check-") as directory:
            for name, (binary, _) in APPS.items():
                bundle = self.dest / f"{name}.app"
                iconset = Path(directory) / f"{binary}.iconset"
                subprocess.run(
                    [
                        "/usr/bin/iconutil",
                        "-c",
                        "iconset",
                        "-o",
                        iconset,
                        bundle / "Contents/Resources/AppIcon.icns",
                    ],
                    check=True,
                    capture_output=True,
                )
                for size in (16, 32, 128, 256, 512):
                    for scale, suffix in ((1, ""), (2, "@2x")):
                        slot = f"icon_{size}x{size}{suffix}.png"
                        with self.subTest(app=name, slot=slot):
                            with Image.open(iconset / slot) as icon:
                                pixels = size * scale
                                self.assertEqual(icon.size, (pixels, pixels))
                                self.assertEqual(
                                    icon.convert("RGBA").getpixel((0, 0))[3], 0
                                )

    def test_stdio_arguments_and_exit_status_are_transparent(self):
        payload = (
            '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
            '{"jsonrpc":"2.0","id":2,"method":"工具"}\n'
        ).encode()
        for app, args in (
            (DEFAULT_APP, ["--config", "/path with 空格/config.toml", "up", "--http"]),
            (DEFAULT_APP, ["--config", "/local/config.toml", "drive-publisher"]),
            (CUSTOM_APP, ["codex", "--runtime", 'path with "quotes" & spaces']),
            (CUSTOM_APP, ["agy", "--runtime", "/path/记忆"]),
        ):
            with self.subTest(app=app, args=args):
                child = subprocess.run(
                    self.launch_command(app, *args),
                    input=payload,
                    capture_output=True,
                    env=self.fixture_env("stdio"),
                    timeout=8,
                )
                self.assertEqual(child.returncode, 29)
                self.assertEqual(child.stdout, payload)
                self.assertEqual(json.loads(child.stderr), [args, True])

    def test_menu_and_notification_click_select_the_same_run(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "action-test"
            subprocess.run(
                [
                    "/usr/bin/xcrun",
                    "clang",
                    "-fobjc-arc",
                    "-Werror",
                    "-I",
                    str(BUILDER.parent),
                    str(Path(__file__).with_name("native_gemini_action.m")),
                    str(BUILDER.parent / "menubar_state.m"),
                    "-framework",
                    "AppKit",
                    "-framework",
                    "UserNotifications",
                    "-framework",
                    "Foundation",
                    "-lsqlite3",
                    "-o",
                    str(binary),
                ],
                check=True,
                timeout=60,
            )
            subprocess.run([binary], check=True, timeout=8)

    def test_notification_command_is_consumed_by_native_bridge(self):
        result = subprocess.run(
            self.launch_command(DEFAULT_APP, "--notify-run"),
            check=False,
            capture_output=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, 64)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))

        invalid = subprocess.run(
            self.launch_command(DEFAULT_APP, "--notify-run", "fixture", "", ""),
            capture_output=True,
            text=True,
            timeout=8,
        )
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(invalid.stdout, "")
        self.assertIn("notification arguments are empty", invalid.stderr)

    def test_menubar_snapshot_defaults_to_idle_for_empty_bridge(self):
        config, _ = self.menu_fixture()
        view = self.menu_snapshot(config)
        self.assertEqual(
            (view["level"], view["label"], view["port"]), ("idle", "☁️", 8376)
        )
        self.assertEqual(view["event_seq"], 0)
        self.assertIsNone(view["run_id"])
        self.assertIsNone(view["gemini_prompt"])
        self.assertIsNone(view["database_error"])
        self.assertEqual(view["active_runs"], [])
        self.assertEqual(view["recent_runs"], [])
        self.assertEqual(view["projects"], [])

    def test_menubar_reads_project_and_link_actions_from_readonly_snapshot(self):
        config, store = self.menu_fixture()
        run, _ = self.add_run(store, "running", name="预览验收")
        with store.tx(False) as db:
            task = db.execute("SELECT task FROM runs WHERE id=?", (run,)).fetchone()[0]
        groups = Projects(store)
        project = groups.create(
            OWNER,
            {"slug": "native", "name": "菜单栏项目", "key_docs": ["doc-1", "验收清单"]},
        )
        groups.add_links(
            OWNER,
            project["id"],
            [
                {"kind": "task", "target_id": task, "sort_order": 1},
                {"kind": "codex", "target_id": "fixture-codex", "sort_order": 2},
                {
                    "kind": "gemini",
                    "url": "https://gemini.google.com/app/fixture",
                    "sort_order": 3,
                },
                {"kind": "agy", "target_id": "fixture-acp", "sort_order": 4},
            ],
        )
        with store.tx() as db:
            db.execute(
                """INSERT INTO project_links(id,project,kind,target_id,url,sort_order)
                   VALUES(?,?,'gemini','unsafe','file:///private/tmp/fixture',5)""",
                (uid(), project["id"]),
            )
        before = store.path.read_bytes()
        (snapshot,) = self.menu_snapshot(config)["projects"]
        self.assertEqual(store.path.read_bytes(), before)
        self.assertEqual(snapshot["slug"], "native")
        self.assertEqual(snapshot["key_docs"], ["doc-1", "验收清单"])
        links = snapshot["links"]
        self.assertEqual([link["sort_order"] for link in links], [1, 2, 3, 4, 5])
        self.assertEqual(links[0]["task"]["run_id"], run)
        self.assertEqual(links[0]["state_text"], "执行中")
        self.assertEqual(links[1]["open_url"], "codex://threads/fixture-codex")
        self.assertEqual(links[2]["open_url"], "https://gemini.google.com/app/fixture")
        self.assertNotIn("open_url", links[3])
        self.assertNotIn("open_url", links[4])
        for key in ("gemini_prompt", "codex_agy_prompt"):
            self.assertIn("get_project_context('native')", snapshot[key])
            self.assertIn(task, snapshot[key])
            self.assertIn("doc-1", snapshot[key])

    def test_project_menu_filters_archived_tasks_and_supports_v15(self):
        config, store = self.menu_fixture()
        Projects(store).create(OWNER, {"slug": "menu", "name": "Menu"})
        tasks = Tasks(store)
        active, archived = [
            tasks.create(OWNER, name, name, project="menu")["task_id"]
            for name in ("active", "archived")
        ]
        with store.tx() as db:
            store.set_task_archived(db, archived, True)
        project = self.menu_snapshot(config)["projects"][0]
        self.assertEqual([link["target_id"] for link in project["links"]], [active])
        self.assertNotIn(archived, project["gemini_prompt"])
        with store.tx() as db:
            db.execute("ALTER TABLE tasks DROP COLUMN archived")
            db.execute("PRAGMA user_version=15")
        project = self.menu_snapshot(config)["projects"][0]
        self.assertEqual(
            {link["target_id"] for link in project["links"]}, {active, archived}
        )

    def test_menubar_preserves_run_snapshot_before_project_table_migration(self):
        config, store = self.menu_fixture()
        run, _ = self.add_run(store, "running")
        with store.tx() as db:
            restore_v11_schema(db)
            db.execute("ALTER TABLE tasks DROP COLUMN workspace")
            db.execute("DROP TABLE custom_workspaces")
            db.execute("DROP TABLE project_links")
            db.execute("DROP TABLE projects")
            for field in (
                "parent_task",
                "session_role",
                "session_name",
                "source_chat",
                "worktree_path",
                "worktree_branch",
                "worktree_base",
                "worktree_state",
            ):
                db.execute(f"ALTER TABLE tasks DROP COLUMN {field}")
            db.execute("PRAGMA user_version=8")
        view = self.menu_snapshot(config)
        self.assertEqual(view["projects"], [])
        self.assertEqual(view["run_id"], run)
        self.assertIsNone(view["database_error"])

    def test_menubar_resolves_named_sessions_and_exposes_actions_for_each_run(self):
        config, store = self.menu_fixture()
        groups = Projects(store)
        groups.create(
            OWNER, {"slug": "board", "name": "棋盘", "key_docs": ["棋盘规格"]}
        )
        tasks = Tasks(store)
        parent = tasks.create(OWNER, "棋盘任务", "parent", project="board")["task_id"]
        parallel = tasks.create(OWNER, "棋盘并行搜集", "parallel", project="board")[
            "task_id"
        ]
        child = tasks.create(OWNER, "原始任务", "child")["task_id"]
        previous, _ = self.add_run(store, "completed", task=child, summary="历史摘要")
        active, _ = self.add_run(
            store, "running", task=child, plan=2, summary="正在核对棋盘颜色"
        )
        recent, _ = self.add_run(store, "completed", name="最近的任务")
        tree = store.settings.workspace.with_name("棋盘 worktree")
        with store.tx() as db:
            Tasks.add_binding(db, child, 0, "fixture-art", private=True)
            db.execute(
                "UPDATE tasks SET plan=2,worktree_path=?,worktree_branch=? WHERE id=?",
                (str(tree), "work/board", child),
            )
            db.execute("UPDATE runs SET thread='fixture-art' WHERE id=?", (active,))
            db.execute("UPDATE runs SET thread='fixture-recent' WHERE id=?", (recent,))
        tasks.update_session(
            OWNER,
            child,
            parent_task_id=parent,
            session_name="美术主开发",
            source_chat="@原型图",
            session_role="subagent",
        )
        codex = config.parent / "codex file"
        codex.mkdir()
        index = codex / "session_index.jsonl"
        index.write_text(
            "\n".join(
                [
                    json.dumps({"id": "fixture-art", "thread_name": "旧名"}),
                    "{bad json",
                    json.dumps({"id": "fixture-art", "thread_name": "真实 Codex 会话"}),
                    json.dumps(
                        {"id": "fixture-recent", "thread_name": "最近 Codex 会话"}
                    ),
                ]
            )
        )
        before = store.path.read_bytes(), index.read_bytes()
        view = self.menu_snapshot(config, codex_home=codex)
        self.assertEqual((store.path.read_bytes(), index.read_bytes()), before)
        (entry,) = view["active_runs"]
        self.assertEqual(entry["parent_task_id"], parent)
        self.assertEqual(entry["session_role"], "subagent")
        self.assertEqual(
            entry["display_title"],
            "🔵 [棋盘] 美术主开发（真实 Codex 会话） ← Gemini「@原型图」 · 执行中",
        )
        self.assertEqual(entry["open_url"], "codex://threads/fixture-art")
        self.assertIn(active, entry["gemini_prompt"])
        done, old = view["recent_runs"]
        self.assertEqual(done["codex_title"], "最近 Codex 会话")
        self.assertEqual(done["open_url"], "codex://threads/fixture-recent")
        self.assertIn(recent, done["gemini_prompt"])
        self.assertIn("任务「最近的任务」", done["task_gemini_prompt"])
        self.assertNotIn("项目「", done["task_gemini_prompt"])
        linked = next(
            link for link in view["projects"][0]["links"] if link["target_id"] == child
        )
        self.assertEqual(linked["task"]["source_chat"], "@原型图")
        self.assertEqual(
            linked["display_title"], "↳ 子 美术主开发（真实 Codex 会话） · 执行中"
        )
        self.assertEqual(linked["open_url"], entry["open_url"])
        prompt = linked["gemini_prompt"]
        for value in (
            "项目「棋盘」- 任务「美术主开发」",
            f"task_id：{child}",
            str(store.settings.workspace),
            f"{tree}（分支：work/board）",
            "真实 Codex 会话（codex://threads/fixture-art）",
            "最新 Plan：v2",
            f"最近 Run：{active}（执行中）",
            "正在核对棋盘颜色",
            "关键文档：棋盘规格",
        ):
            self.assertIn(value, prompt)
        for value in (parent, parallel, "棋盘并行搜集", previous, "历史摘要", recent):
            self.assertNotIn(value, prompt)
        self.assertEqual(entry["task_gemini_prompt"], prompt)
        self.assertEqual(old["task_gemini_prompt"], prompt)
        self.assertIn(previous, old["gemini_prompt"])

        main = next(
            link for link in view["projects"][0]["links"] if link["target_id"] == parent
        )
        self.assertTrue(main["display_title"].startswith("⭐ 主"))
        self.assertIn("项目「棋盘」- 任务「棋盘任务」", main["gemini_prompt"])
        self.assertNotIn(child, main["gemini_prompt"])
        degraded = self.menu_snapshot(config, codex_home=codex / "missing")
        self.assertEqual(degraded["active_runs"][0]["codex_title"], "")
        self.assertEqual(degraded["active_runs"][0]["open_url"], entry["open_url"])

    def test_menubar_snapshot_classifies_runs_and_builds_gemini_prompt(self):
        for state, (level, label, state_text) in {
            "queued": ("running", "🔵 监工中", "等待执行"),
            "dispatching": ("running", "🔵 监工中", "正在派发"),
            "running": ("running", "🔵 监工中", "执行中"),
            "cancelling": ("running", "🔵 监工中", "正在取消"),
            "completed": ("completed", "🟢 已完成", "已完成"),
            "failed": ("failed", "🔴 失败", "执行失败"),
            "waiting_input": ("attention", "🟠 待处理", "等待输入"),
            "waiting_quota": ("attention", "🟠 待处理", "等待额度"),
            "waiting_memory": ("attention", "🟠 待处理", "等待记忆"),
            "uncertain": ("attention", "🟠 待处理", "结果待确认"),
            "cancelled": ("idle", "☁️", "已取消"),
        }.items():
            with self.subTest(state=state):
                config, store = self.menu_fixture(port=8391)
                run, seq = self.add_run(store, state, summary="第一行\n第二行")
                view = self.menu_snapshot(config)
                self.assertEqual(view["state"], state)
                self.assertEqual(
                    (view["level"], view["label"], view["state_text"]),
                    (level, label, state_text),
                )
                self.assertEqual((view["run_id"], view["short_id"]), (run, run[:8]))
                self.assertEqual(view["task_name"], f"检查任务 · {state}")
                self.assertEqual(view["summary"], "第一行 第二行")
                self.assertEqual(view["port"], 8391)
                self.assertEqual(view["state_event_seq"], seq)
                self.assertEqual(
                    view["gemini_prompt"],
                    f'请调用 get_run("{run}") 查看这轮的执行结果与产出文件，'
                    "并结合本地工作区向我汇报验收结论。",
                )
                (entry,) = view["active_runs"] + view["recent_runs"]
                self.assertEqual(entry["state_text"], state_text)
                if level in ("completed", "failed", "attention"):
                    read = self.menu_snapshot(config, "--last-seen-seq", str(seq))
                    self.assertEqual(read["run_id"], run)
                    self.assertEqual(read["state_text"], state_text)
                    self.assertEqual(
                        read["level"], "idle" if level != "attention" else level
                    )

    def test_menubar_snapshot_shows_concurrent_runs_and_recent_execution(self):
        config, store = self.menu_fixture()
        first, _ = self.add_run(store, "running", name="桌面投递")
        second, _ = self.add_run(store, "running", name="独立沙箱")
        done, _ = self.add_run(store, "completed")
        queued, seq = self.add_run(store, "queued")
        view = self.menu_snapshot(config)
        self.assertEqual((view["label"], view["level"]), ("🔵 监工中 (2)", "running"))
        self.assertEqual(view["event_seq"], seq)
        self.assertEqual(
            [
                (run["run_id"], run["task_name"], run["state_text"])
                for run in view["active_runs"]
            ],
            [(first, "桌面投递", "执行中"), (second, "独立沙箱", "执行中")],
        )
        self.assertEqual([run["run_id"] for run in view["recent_runs"]], [queued, done])

        with store.tx() as db:
            db.execute("UPDATE runs SET state='waiting_input' WHERE id=?", (second,))
        view = self.menu_snapshot(config)
        self.assertEqual(view["label"], "🔵 监工中 (2)")
        self.assertEqual((view["run_id"], view["state_text"]), (second, "等待输入"))
        self.assertEqual(view["active_runs"][0]["symbol"], "🟠")

    def test_menubar_favors_worker_blocker_over_newer_queued_runs(self):
        config, store = self.menu_fixture()
        blocker, seq = self.add_run(store, "uncertain", action="核对原轮次")
        queued = [self.add_run(store, "queued")[0] for _ in range(4)]
        view = self.menu_snapshot(config, "--last-seen-seq", str(seq))
        self.assertEqual(view["run_id"], blocker)
        self.assertEqual(view["summary"], "核对原轮次")
        self.assertEqual(view["level"], "attention")
        self.assertEqual(
            [entry["run_id"] for entry in view["recent_runs"]], queued[:0:-1]
        )

    def test_menubar_badge_uses_settlement_order_and_ignores_unrelated_events(self):
        config, store = self.menu_fixture()
        old, _ = self.add_run(store, "running")
        newer, _ = self.add_run(store, "failed")
        with store.tx() as db:
            task = db.execute("SELECT task FROM runs WHERE id=?", (old,)).fetchone()[0]
            db.execute("UPDATE runs SET state='completed' WHERE id=?", (old,))
            store.event(db, task, old, "completed")
        view = self.menu_snapshot(config)
        self.assertEqual((view["run_id"], view["level"]), (old, "completed"))
        self.assertEqual(view["recent_runs"][0]["run_id"], newer)
        with store.tx() as db:
            store.event(db, task, old, "reviewed")
        read = self.menu_snapshot(
            config, "--last-seen-seq", str(view["state_event_seq"])
        )
        self.assertEqual((read["run_id"], read["level"]), (old, "idle"))
        self.assertGreater(read["event_seq"], read["state_event_seq"])

    def test_menubar_reads_readonly_database_and_never_creates_missing_database(self):
        config, store = self.menu_fixture()
        run, _ = self.add_run(store, "running")
        path = store.path
        before = path.read_bytes(), path.stat().st_mtime_ns
        path.chmod(0o400)
        path.parent.chmod(0o500)
        try:
            self.assertEqual(self.menu_snapshot(config)["run_id"], run)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            self.assertEqual(list(path.parent.iterdir()), [path])
        finally:
            path.parent.chmod(0o700)
            path.chmod(0o600)
        path.unlink()
        view = self.menu_snapshot(config)
        self.assertEqual(view["level"], "unavailable")
        self.assertIsNotNone(view["database_error"])
        self.assertEqual(list(path.parent.iterdir()), [])

    def test_menubar_sees_live_wal_without_changing_sqlite_files(self):
        config, store = self.menu_fixture()
        with closing(sqlite3.connect(store.path)) as live:
            live.execute("PRAGMA journal_mode=WAL")
            run, _ = self.add_run(store, "running")
            live.execute("BEGIN")
            live.execute("SELECT COUNT(*) FROM runs").fetchone()
            paths = sorted(store.path.parent.iterdir())
            before = [path.read_bytes() for path in paths]
            self.assertEqual(self.menu_snapshot(config)["run_id"], run)
            self.assertEqual(sorted(store.path.parent.iterdir()), paths)
            self.assertEqual([path.read_bytes() for path in paths], before)

    def test_menubar_busy_database_returns_unavailable_then_recovers(self):
        config, store = self.menu_fixture()
        with closing(sqlite3.connect(store.path)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.menu_snapshot(config)["level"], "unavailable")
        self.assertEqual(self.menu_snapshot(config)["level"], "idle")

    def test_forwards_graceful_signals_from_live_native_parent(self):
        for app in APPS:
            for signum in (signal.SIGTERM, signal.SIGINT):
                with (
                    self.subTest(app=app, signum=signum),
                    subprocess.Popen(
                        self.launch_command(app),
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=self.fixture_env("signals"),
                    ) as parent,
                ):
                    try:
                        self.stream_ready(parent.stdout)
                        child = json.loads(parent.stdout.readline())
                        self.assertEqual(child["parent"], parent.pid)
                        self.assertNotEqual(child["pid"], parent.pid)
                        self.assertIsNone(parent.poll())
                        parent.send_signal(signum)
                        self.assertEqual(parent.wait(timeout=8), 23)
                        stdout, stderr = parent.communicate(timeout=4)
                        self.assertEqual(stdout, b"")
                        self.assertEqual(
                            stderr, f"child stopped with {signum}\n".encode()
                        )
                    finally:
                        if parent.poll() is None:
                            parent.communicate(timeout=4)

    def test_parent_releases_unused_pipe_endpoints(self):
        with subprocess.Popen(
            self.launch_command(CUSTOM_APP),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.fixture_env("closed-stream"),
        ) as parent:
            try:
                self.stream_ready(parent.stdout)
                self.assertEqual(parent.stdout.read(1), b"")
                self.assertIsNone(parent.poll())
            finally:
                parent.communicate(timeout=4)
            self.assertEqual(parent.returncode, 0)

    def test_signal_exit_status_is_preserved(self):
        result = subprocess.run(
            self.launch_command(CUSTOM_APP),
            env=self.fixture_env("signaled"),
            capture_output=True,
            timeout=8,
        )
        self.assertEqual(result.returncode, -signal.SIGTERM)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))

    def test_build_rejects_collisions_with_existing_apps(self):
        result = subprocess.run(
            self.build_command, capture_output=True, text=True, timeout=8
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("already exists", result.stderr)
        self.assertEqual(set(self.dest.iterdir()), set(self.build_paths))
