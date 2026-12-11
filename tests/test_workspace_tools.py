import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.local_oauth import LocalIssuer
from bridge.server import create
from bridge.store import Store
from bridge.tasks import Tasks
from bridge.web_entry import StatelessMCP, make_app
from bridge.workspace_check import (
    MAX_CONCURRENT_CHECKS,
    TAIL,
    allowed_argv,
    cancel_check,
    get_check,
    run_check,
    shutdown_checks,
)
from bridge.workspace_config import load_project_config
from bridge.workspace_edit import FILE_LIMIT, apply_edits, change_file
from bridge.workspace_inspect import inspect_workspace
from bridge.workspace_slices import read_slices


class WorkspaceTools(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp / "work"
        self.root.mkdir()
        self.store = Store(Settings(self.root, self.temp / "state"))
        self.addAsyncCleanup(shutdown_checks)

    def write(self, path, content, **kwargs):
        return change_file(
            self.store, OWNER, path, None, None, content=content, **kwargs
        )

    def edit(self, path, *pairs):
        return change_file(
            self.store,
            OWNER,
            path,
            None,
            None,
            edits=[{"target": t, "replacement": r} for t, r in pairs],
        )

    def test_v14_upgrade_and_mode_validation(self):
        with self.store.tx() as db:
            db.execute("DROP TABLE workspace_modes")
            db.execute("PRAGMA user_version=14")
        store = Store(self.store.settings)
        self.assertEqual(store.workspace_mode(self.root), "rw")
        for path, mode in [(self.root, "invalid"), (self.temp, "rw")]:
            with self.assertRaises(Fault):
                store.set_workspace_mode(path, mode)
        store.set_workspace_mode(self.root, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.write("missing/doc", "hello")
        self.assertFalse((self.root / "missing").exists())
        store.set_workspace_mode(self.root, "rw")
        self.write("missing/doc", "hello")

    def test_parent_workspace_cannot_overwrite_nested_readonly_project(self):
        nested = self.root / "nested"
        nested.mkdir()
        self.store.add_workspace(nested)
        self.store.set_workspace_mode(nested, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.write("nested/notes.md", "changed")
        self.write("sibling.md", "ok")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            self.store.require_writable_workspace(self.root, recursive=True)

    def test_atomic_file_creation_overwrite_and_limits(self):
        self.write("nested/doc.md", "甲" * (FILE_LIMIT // 3))
        path = self.root / "nested/doc.md"
        path.chmod(0o750)
        before = path.stat()
        for text, overwrite in [
            ("existing", False),
            ("甲" * (FILE_LIMIT // 3 + 1), True),
        ]:
            with self.assertRaises(Fault):
                self.write("nested/doc.md", text, overwrite=overwrite)
        self.assertEqual(before.st_ino, path.stat().st_ino)
        self.write("nested/doc.md", "updated", overwrite=True)
        self.assertEqual(path.read_text(), "updated")
        self.assertEqual(path.stat().st_mode & 0o777, 0o750)
        self.assertNotEqual(path.stat().st_ino, before.st_ino)
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_original_unique_nonoverlapping_edits_and_nearby_lines(self):
        original = "first\r\nsecond\r\nconst width = 320\r\nlast\r\n"
        self.write("code", original)
        path = self.root / "code"
        before = path.stat()
        with self.assertRaisesRegex(Fault, "3: const width = 320"):
            self.edit("code", ("first", "changed"), ("const width = 321", "x"))
        with self.assertRaisesRegex(Fault, "edit_overlap"):
            self.edit("code", ("first", "x"), ("irst", "y"))
        with self.assertRaisesRegex(Fault, "匹配不唯一"):
            self.edit("code", ("\r\n", "\n"))
        self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(path.read_bytes(), original.encode())
        self.assertEqual(list(self.root.iterdir()), [path])
        self.edit("code", ("first", "second"), ("second", "first"))
        self.assertEqual(
            path.read_bytes(),
            original.replace("first\r\nsecond", "second\r\nfirst").encode(),
        )

    def test_paths_credentials_symlinks_and_hardlinks(self):
        secret = self.temp / "external"
        secret.write_text("safe")
        (self.root / "linked").symlink_to(self.temp, target_is_directory=True)
        (self.root / "leaf").symlink_to(secret)
        os.link(secret, self.root / "hard")
        for name in (
            "../external",
            str(secret),
            ".GiT/config",
            ".env",
            ".env.dev",
            "dir/.env.test",
            "cert.PEM",
            "prod.key",
            "cert.p12",
            "credentials.json",
            "client_secret.json",
            "id_ed25519",
            "leaf",
            "linked/external",
            "hard",
        ):
            with self.subTest(name=name), self.assertRaises(Fault):
                self.write(name, "bad", overwrite=True)
            with self.subTest(edit=name), self.assertRaises(Fault):
                self.edit(name, ("safe", "bad"))
        self.assertEqual(secret.read_text(), "safe")

    def test_slices_ranges_search_windows_and_defaults(self):
        rows = [str(i) for i in range(1, 151)]
        for i in (2, 4, 10, 14, 20, 30):
            rows[i - 1] = "Straße"
        self.write("data", "\r\n".join(rows))
        specs = [
            {},
            {"start_line": 148},
            {"start_line": 999, "end_line": 1000},
            {"keyword": "STRASSE", "context_lines": 1},
            {"symbol": "straße", "context_lines": -1, "max_matches": 100},
            {"keyword": "straße", "context_lines": 100, "max_matches": 0},
            {"keyword": "absent"},
        ]
        report = read_slices(self.store, OWNER, [{"path": "data", **s} for s in specs])
        self.assertFalse(report["truncated"])
        texts = [s["text"] for s in report["slices"]]
        self.assertEqual(texts[0].splitlines()[-1], "120: 120")
        self.assertEqual(texts[1], "148: 148\n149: 149\n150: 150")
        self.assertEqual(texts[2], "150: 150")
        self.assertEqual(
            texts[3], "1: 1\n2: Straße\n3: 3\n4: Straße\n5: 5\n9: 9\n10: Straße\n11: 11"
        )
        self.assertEqual(
            texts[4].splitlines(), [f"{i}: Straße" for i in (2, 4, 10, 14, 20)]
        )
        self.assertEqual(len(texts[5].splitlines()), 62)
        self.assertEqual(texts[6], "")

    def test_slice_boundaries_and_isolated_errors(self):
        external = self.temp / "outside"
        external.write_text("private")
        (self.root / "link").symlink_to(external)
        (self.root / "dirlink").symlink_to(self.temp)
        os.link(external, self.root / "hard")
        os.mkfifo(self.root / "pipe")
        (self.root / "binary").write_bytes(b"x\x00y")
        (self.root / "bad-utf8").write_bytes(b"\xff")
        self.write("good", "read me")
        self.write("cloud", "unavailable")
        inode = (self.root / "cloud").stat().st_ino
        bad = [
            {"path": p}
            for p in (
                "link",
                "dirlink/outside",
                "hard",
                "pipe",
                "binary",
                "bad-utf8",
                "cloud",
                "missing",
                ".gptjimi.json",
                "../outside",
                "secrets/good",
                "Credentials.JSON",
            )
        ]
        bad += [
            {"path": "good", "start_line": 2, "end_line": 1},
            {"path": "good", "start_line": True},
            {},
        ]
        with patch(
            "bridge.workspace_paths.is_dataless",
            side_effect=lambda st: st.st_ino == inode,
        ):
            items = read_slices(self.store, OWNER, bad + [{"path": "good"}])["slices"]
        for spec, item in zip(bad, items):
            self.assertEqual(set(item), {"path", "error", "detail"}, item)
            self.assertEqual(item["path"], spec.get("path"))
        self.assertEqual(items[6]["error"], "dataless")
        self.assertEqual(items[-1]["text"], "1: read me")
        for specs in ([], [{}] * 17):
            with self.assertRaises(Fault):
                read_slices(self.store, OWNER, specs)
        for actor, root in (("visitor", None), (OWNER, str(self.temp))):
            with self.assertRaises(Fault):
                read_slices(self.store, actor, [{"path": "link"}], root)

    def test_slice_file_and_aggregate_caps(self):
        self.write("data", "甲" * 31_000)
        report = read_slices(self.store, OWNER, [{"path": "data"}] * 3)
        self.assertTrue(report["truncated"])
        self.assertEqual([len(s["text"]) for s in report["slices"]], [31003, 16997, 0])
        # Reading the prefix cuts through a multibyte character.
        (self.root / "big").write_bytes(
            b"a\n" + b"x" * (FILE_LIMIT - 3) + "甲\nneedle".encode()
        )
        report = read_slices(
            self.store,
            OWNER,
            [
                {"path": "big", "end_line": 1},
                {"path": "big", "keyword": "needle"},
            ],
        )
        self.assertTrue(report["truncated"])
        self.assertEqual([s["text"] for s in report["slices"]], ["1: a", ""])

    def test_config_precedence_fallback_and_unsafe_files(self):
        primary = self.root / ".gptjimi.json"
        fallback = self.root / ".gemini-devkit.json"
        self.assertIsNone(load_project_config(self.root).config_file)
        fallback.write_text(json.dumps({"checks": {"one": "pytest"}}))
        for content in ["{broken", "[]", " " * 65537, "[" * 1200 + "]" * 1200]:
            primary.write_text(content)
            self.assertEqual(load_project_config(self.root).config_file, fallback.name)
        primary.write_text(
            json.dumps(
                {
                    "skill_roots": [
                        "custom",
                        "../external",
                        "/tmp",
                        "",
                        None,
                        ".git",
                        "credentials/sub",
                    ],
                    "doc_roots": ["docs", False],
                    "checks": {"one": "ruff check", "python_syntax": True},
                    "verify_lanes": {"one": "pytest", "two": "npm test", "bad": []},
                }
            )
        )
        config = load_project_config(self.root)
        self.assertEqual(config.config_file, primary.name)
        self.assertEqual(config.skill_roots, ["custom"])
        self.assertEqual(config.doc_roots, ["docs"])
        self.assertEqual(config.lanes, {"one": "ruff check", "two": "npm test"})
        primary.unlink()
        primary.symlink_to(fallback)
        self.assertEqual(load_project_config(self.root).config_file, fallback.name)
        primary.unlink()
        os.link(fallback, primary)
        self.assertIsNone(load_project_config(self.root).config_file)

    def test_inspect_rules_skill_metadata_filter_and_check_lanes(self):
        (self.root / ".gptjimi.json").write_text(
            json.dumps(
                {
                    "skill_roots": ["extra", "extra/group", "link", "../external"],
                    "checks": {"lint": "npx eslint .", "shell": "pytest; echo nope"},
                    "verify_lanes": {
                        "lint": "false",
                        "go": "go test ./...",
                        "bad": True,
                    },
                }
            )
        )
        for path, content in {
            ".agents/skills/docs/SKILL.md": "---\nname: 'Guides'\ndescription: >-\n  Design and\n  review\n---\n# Body",
            "extra/group/deep/tool/SKILL.md": "# Custom tool\n",
            "extra/group/deep/tool/deeper/SKILL.md": "ignored unless visited from extra/group",
            "extra/credentials/SKILL.md": "private",
            "external/SKILL.md": "outside skill roots",
            "AGENTS.md": "界" * 350,
            ".cursorrules": "Use UTF-8",
        }.items():
            file = self.root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
        (self.root / "GEMINI.md").symlink_to(self.root / "AGENTS.md")
        (self.root / "link").symlink_to(self.root / "external")
        (self.root / ".claude").symlink_to(self.root / ".agents")
        (self.root / "extra/linked").symlink_to(self.root / "external")
        (self.root / "extra/SKILL.md").symlink_to(self.root / "AGENTS.md")

        def inspect(keyword=None):
            return inspect_workspace(self.store, OWNER, None, None, 0, keyword)

        info = inspect()
        self.assertEqual(info["tree"], [])
        self.assertEqual(info["config_file"], ".gptjimi.json")
        self.assertEqual(
            info["rules"],
            [
                {"path": "AGENTS.md", "bytes": 1050, "preview": "界" * 300},
                {"path": ".cursorrules", "bytes": 9, "preview": "Use UTF-8"},
            ],
        )
        self.assertEqual(
            {s["name"] for s in info["skills"]}, {"tool", "Guides", "deeper"}
        )
        self.assertEqual(
            info["checks"],
            [
                {"lane": "lint", "command": "npx eslint ."},
                {"lane": "go", "command": "go test ./..."},
            ],
        )
        for term in ("GuIdEs", "docs/SKILL", "AND REVIEW"):
            self.assertEqual(
                inspect(term)["skills"],
                [
                    {
                        "name": "Guides",
                        "path": ".agents/skills/docs/SKILL.md",
                        "description": "Design and review",
                    }
                ],
            )
        self.assertEqual(inspect("custom tool")["skills"][0]["name"], "tool")

    def test_skill_cap_depth_and_dataless_metadata(self):
        skills = self.root / ".codex/skills"
        for i in range(45):
            path = skills / str(i) / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(f"\n# skill {i}")
        too_deep = skills / "a/b/c/d/SKILL.md"
        too_deep.parent.mkdir(parents=True)
        too_deep.write_text("# Hidden by depth")
        self.write("CLAUDE.md", "cloud")
        cloud = {(self.root / "CLAUDE.md").stat().st_ino, (skills / "1").stat().st_ino}
        with patch(
            "bridge.workspace_paths.is_dataless",
            side_effect=lambda st: st.st_ino in cloud,
        ):
            report = inspect_workspace(self.store, OWNER, None, None, 0)
            self.assertEqual(len(report["skills"]), 40)
            self.assertNotIn("1", [s["name"] for s in report["skills"]])
            self.assertEqual(report["rules"], [])
            self.assertEqual(
                inspect_workspace(self.store, OWNER, None, None, 0, "hidden")["skills"],
                [],
            )
            self.assertEqual(
                inspect_workspace(self.store, OWNER, None, None, 0, "skill 44")[
                    "skills"
                ][0]["name"],
                "44",
            )

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Tester",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=self.root,
            text=True,
        ).strip()

    def test_inspect_status_documents_depth_and_worktree_scope(self):
        self.git("init", "-q", "-b", "main")
        self.write("README.md", "hi")
        self.git("add", "README.md")
        for i in range(6):
            self.git("commit", "--allow-empty", "-qm", f"commit {i}")
        self.write("src/lib/data", "data")
        self.write("README.md", "updated", overwrite=True)
        for skipped in [".venv", "node_modules"]:
            (self.root / skipped).mkdir()
        info = inspect_workspace(self.store, OWNER, None, None, 2)
        self.assertEqual(info["documents"], ["README.md"])
        self.assertEqual(info["tree"], ["README.md", "src/", "src/lib/"])
        self.assertEqual(info["git"]["branch"], "main")
        self.assertEqual(info["git"]["dirty_files"], 2)
        self.assertEqual(
            [s.split(" ", 1)[1] for s in info["git"]["commits"]],
            [f"commit {i}" for i in reversed(range(1, 6))],
        )
        task = Tasks(self.store).create(OWNER, "tree", "tree", use_worktree=True)[
            "task_id"
        ]
        report = inspect_workspace(self.store, OWNER, None, task, 1)
        tree = Path(report["workspace"])
        self.assertEqual(report["git"]["branch"], f"wt/{task[:8]}")
        change_file(self.store, OWNER, "only-in-tree", None, task, content="yes")
        self.assertTrue((tree / "only-in-tree").exists())
        self.assertEqual(
            read_slices(self.store, OWNER, [{"path": "only-in-tree"}], task_id=task)[
                "slices"
            ][0]["text"],
            "1: yes",
        )
        with self.assertRaisesRegex(Fault, "workspace_mismatch"):
            read_slices(self.store, OWNER, [{"path": "only-in-tree"}], str(tree))
        self.assertFalse((self.root / "only-in-tree").exists())
        with self.assertRaises(Fault):
            change_file(self.store, OWNER, "other", str(tree), None, content="no")
        self.store.set_workspace_mode(self.root, "ro")
        with self.assertRaisesRegex(Fault, "workspace_read_only"):
            change_file(self.store, OWNER, "other", None, task, content="no")

    def test_builtin_and_custom_command_validation(self):
        (self.root / "demo.swift").touch()
        (self.root / "link").symlink_to(self.temp)
        config = self.temp / "fixture.toml"
        config.write_text(
            f'workspace="{self.root}"\nstate="{self.temp}/state"\ncheck_commands=["make lint", "pytest --strict-config"]'
        )
        prefixes = Settings.load(config).check_commands
        for cmd in (
            "npm run build:prod",
            "pnpm run check-types",
            "npm test",
            "pnpm test",
            "node scripts/check-format.mjs",
            "node scripts/smoke-api.mjs",
            "node --check file.js",
            "npx tsc --noEmit",
            "pytest -q tests",
            "python -m unittest",
            "python3 -m unittest discover -s tests",
            ".venv/bin/python -m unittest",
            "ruff check .",
            "ruff format --check",
            ".venv/bin/ruff check",
            ".venv/bin/ruff format --check",
            "swift demo.swift",
            "make lint src",
            "pytest --strict-config",
        ):
            with self.subTest(allowed=cmd):
                self.assertTrue(allowed_argv(self.root, cmd, prefixes))
        for cmd in (
            "sh",
            "npm run danger",
            "npm run build --prefix ../outside",
            "node -e code",
            "node scripts/check-../x.mjs",
            "node --check /etc/passwd",
            "node --check link/file",
            "pytest ../external",
            "pytest -p external",
            "ruff check --fix",
            "make lintExtra",
            "make lint ../../external",
            "python -m unittest @file",
            "swift -e",
            "npx tsc --outDir /tmp",
            *(
                f"pytest {op} other"
                for op in ["|", "&&", "||", ";", ">", "<", "`", "$("]
            ),
        ):
            with self.subTest(denied=cmd), self.assertRaises(Fault):
                allowed_argv(self.root, cmd, prefixes)

    async def test_check_capture_and_timeout_kills_descendant_after_leader_exit(self):
        bin_dir = self.root / ".venv/bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "python").symlink_to(Path(sys.executable).resolve())
        test = self.root / "test_project.py"
        test.write_text(
            "import sys, unittest\nclass Check(unittest.TestCase):\n    def test_ok(self): pass\nprint('a'*20000+'OUT')\nprint('b'*20000+'ERR', file=sys.stderr)"
        )
        command = ".venv/bin/python -m unittest"
        result = await run_check(self.store, OWNER, command, None, None, 100)
        self.assertEqual(result["exit_code"], 0)
        self.assertFalse(result["timed_out"])
        self.assertIn("OUT", result["stdout"])
        self.assertIn("ERR", result["stderr"])
        self.assertLessEqual(len(result["stdout"]) + len(result["stderr"]), 12000)
        test.write_text(
            "import os, subprocess, sys\nfrom pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "Path('pid').write_text(str(child.pid))\nos._exit(0)\n"
        )
        result = await run_check(self.store, OWNER, command, None, None, 0)
        self.assertTrue(result["timed_out"])
        self.assertLess(result["duration_ms"], 4000)
        self.assertGreaterEqual(result["duration_ms"], 900)
        pid = int((self.root / "pid").read_text())
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            await asyncio.sleep(0.05)
        else:
            self.fail("timed-out descendant survived")

    def check_script(self, source, name="check.py"):
        # The executable prefix is trusted operator configuration. Operands still
        # pass through the production path and argument checks.
        executable = str(Path(sys.executable).resolve())
        self.store = Store(
            Settings(self.root, self.temp / "state", check_commands=(executable,))
        )
        (self.root / name).write_text(source)
        return f"{executable} {name}"

    async def test_one_second_check_times_out_synchronously(self):
        command = self.check_script(
            "import time\nprint('ready', flush=True)\ntime.sleep(60)"
        )
        result = await run_check(self.store, OWNER, command, timeout_seconds=1)
        self.assertEqual(
            set(result), {"exit_code", "duration_ms", "timed_out", "stdout", "stderr"}
        )
        self.assertTrue(result["timed_out"])
        self.assertNotEqual(result["exit_code"], 0)
        self.assertIn("ready", result["stdout"])

    async def test_auto_detach_and_poll(self):
        command = self.check_script("import time\ntime.sleep(0.5)\nprint('done')")
        response = await run_check(
            self.store, OWNER, command, timeout_seconds=5, sync_wait_seconds=0.2
        )
        self.assertEqual(response["status"], "running")
        self.assertRegex(response["check_id"], r"^chk_[0-9a-f]{24}$")
        self.assertEqual(response["workspace"], str(self.root))
        self.assertIn("Immediately call get_workspace_check", response["next_action"])
        result = await get_check(
            self.store, OWNER, response["check_id"], wait_seconds=5
        )
        self.assertEqual(
            (result["status"], result["exit_code"], result["stdout"]),
            ("completed", 0, "done\n"),
        )
        self.assertEqual(
            await get_check(self.store, OWNER, result["check_id"], 0), result
        )

    async def test_background_returns_immediately_and_live_output_is_bounded(self):
        command = self.check_script(
            "from pathlib import Path\nimport sys, time\n"
            "print('x'*30000 + 'OUT', flush=True)\nprint('ERR', file=sys.stderr, flush=True)\n"
            "while not Path('release').exists(): time.sleep(0.01)"
        )
        info = await run_check(
            self.store, OWNER, command, background=True, timeout_seconds=999
        )
        self.assertEqual((info["status"], info["timeout_seconds"]), ("running", 300))
        cid = info["check_id"]
        async with asyncio.timeout(5):
            while True:
                state = await get_check(self.store, OWNER, cid, -10)
                if "OUT" in state["stdout"] and "ERR" in state["stderr"]:
                    break
                await asyncio.sleep(0.01)
        self.assertEqual(len(state["stdout"]), TAIL)
        with patch("bridge.workspace_check.MAX_POLL_WAIT_SECONDS", 0.02):
            self.assertEqual(
                (await get_check(self.store, OWNER, cid, 999))["status"], "running"
            )
        waiter = asyncio.create_task(get_check(self.store, OWNER, cid))
        await asyncio.sleep(0)
        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        (self.root / "release").touch()
        result = await get_check(self.store, OWNER, cid, 5)
        self.assertEqual((result["status"], result["exit_code"]), ("completed", 0))

    async def test_cancel_and_shutdown_reap_process_groups(self):
        command = self.check_script(
            "import os, subprocess, sys, time\nfrom pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "Path('pids').write_text(f'{os.getpid()} {child.pid}')\ntime.sleep(60)"
        )
        for shutdown in (False, True):
            with self.subTest(shutdown=shutdown):
                path = self.root / "pids"
                job = await run_check(self.store, OWNER, command, background=True)
                async with asyncio.timeout(5):
                    while not path.exists() or not path.read_text():
                        await asyncio.sleep(0.01)
                leader, descendant = map(int, path.read_text().split())
                self.assertEqual(os.getpgid(descendant), leader)
                if shutdown:
                    await shutdown_checks()
                else:
                    waiter = asyncio.create_task(
                        get_check(self.store, OWNER, job["check_id"], 5)
                    )
                    await asyncio.sleep(0)
                    cancelled = await cancel_check(self.store, OWNER, job["check_id"])
                    self.assertEqual(
                        cancelled, {"status": "cancelled", "check_id": job["check_id"]}
                    )
                    self.assertEqual((await waiter)["status"], "cancelled")
                async with asyncio.timeout(3):
                    for pid in (leader, descendant):
                        while True:
                            try:
                                os.kill(pid, 0)
                            except ProcessLookupError:
                                break
                            await asyncio.sleep(0.01)
                path.unlink()

    async def test_cancel_during_spawn_reaps_child(self):
        command = self.check_script("import time\ntime.sleep(60)")
        spawn = asyncio.create_subprocess_exec
        created = asyncio.get_running_loop().create_future()
        release = asyncio.Event()

        async def delayed_spawn(*args, **kwargs):
            child = await spawn(*args, **kwargs)
            created.set_result(child.pid)
            await release.wait()
            return child

        with patch(
            "bridge.workspace_check.asyncio.create_subprocess_exec", delayed_spawn
        ):
            job = await run_check(self.store, OWNER, command, background=True)
            try:
                pid = await asyncio.wait_for(created, 5)
                cancel = asyncio.create_task(
                    cancel_check(self.store, OWNER, job["check_id"])
                )
                await asyncio.sleep(0)
            finally:
                release.set()
            self.assertEqual((await cancel)["status"], "cancelled")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_queued_background_command_rechecks_workspace_mode(self):
        command = self.check_script(
            "from pathlib import Path\nPath('executed').touch()"
        )
        slots = asyncio.Semaphore(0)
        job = await run_check(
            self.store, OWNER, command, background=True, workspace_slots=slots
        )
        await asyncio.sleep(0)
        self.store.set_workspace_mode(self.root, "ro")
        slots.release()
        result = await get_check(self.store, OWNER, job["check_id"], 5)
        self.assertEqual(
            (result["status"], result["code"]), ("failed", "workspace_read_only")
        )
        self.assertFalse((self.root / "executed").exists())

    async def test_check_owner_isolation_and_concurrent_limit(self):
        command = self.check_script("import time\ntime.sleep(60)")
        oauth = {
            "issuer": "https://example.org",
            "mode": "local",
            "resource": "https://example.org/mcp",
        }
        self.store = Store(
            Settings(
                self.root,
                self.temp / "state",
                oauth=oauth,
                check_commands=self.store.settings.check_commands,
            )
        )
        checks = [
            await run_check(self.store, OWNER, command, background=True)
            for _ in range(MAX_CONCURRENT_CHECKS)
        ]
        cid = checks[0]["check_id"]
        for actor in (self.store.settings.web_owner, "visitor"):
            for operation in (get_check, cancel_check):
                for check_id in (cid, "missing"):
                    with self.assertRaisesRegex(Fault, "unavailable: 未找到该自检任务"):
                        await operation(self.store, actor, check_id)
        with self.assertRaisesRegex(Fault, "busy: 后台自检并发已满"):
            await run_check(self.store, OWNER, command, timeout_seconds=180)
        await cancel_check(self.store, OWNER, cid)
        replacement = await run_check(self.store, OWNER, command, background=True)
        self.assertEqual(replacement["status"], "running")
        cancelled = await cancel_check(self.store, OWNER, replacement["check_id"])
        self.assertEqual(cancelled["status"], "cancelled")

    async def test_background_lanes_report_progress_and_ordered_results(self):
        quick = self.check_script("print('quick')", "quick.py")
        slow = self.check_script(
            "from pathlib import Path\nimport time\n"
            "while not Path('release').exists(): time.sleep(0.01)\nraise SystemExit(7)",
            "slow.py",
        )
        (self.root / ".gptjimi.json").write_text(
            json.dumps({"checks": {"quick": quick, "slow": slow}})
        )
        job = await run_check(
            self.store, OWNER, lanes=["slow", "quick"], background=True
        )
        self.assertEqual((job["completed_lanes"], job["total_lanes"]), (0, 2))
        cid = job["check_id"]
        async with asyncio.timeout(5):
            while (await get_check(self.store, OWNER, cid, 0))["completed_lanes"] == 0:
                await asyncio.sleep(0.01)
        (self.root / "release").touch()
        result = await get_check(self.store, OWNER, cid, 5)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["ok"])
        self.assertEqual(
            [(r["lane"], r["exit_code"]) for r in result["results"]],
            [("slow", 7), ("quick", 0)],
        )
        self.assertEqual(result["results"][1]["stdout"], "quick\n")

    async def test_background_lanes_share_one_deadline(self):
        command = self.check_script(
            "from pathlib import Path\nimport os, time\nPath(str(os.getpid())).touch()\ntime.sleep(60)"
        )
        commands = {f"lane{i}": command for i in range(8)}
        (self.root / ".gptjimi.json").write_text(json.dumps({"checks": commands}))
        job = await run_check(
            self.store, OWNER, all_lanes=True, background=True, timeout_seconds=1
        )
        result = await get_check(self.store, OWNER, job["check_id"], 5)
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual([r["lane"] for r in result["results"]], list(commands))
        self.assertTrue(all(r["timed_out"] for r in result["results"]))
        self.assertEqual(len(list(self.root.glob("[0-9]*"))), 4)

    async def test_finished_check_retention_and_expiry(self):
        command = self.check_script("pass")
        with patch("bridge.workspace_check.MAX_RETAINED_CHECKS", 1):

            async def finish():
                job = await run_check(self.store, OWNER, command, background=True)
                result = await get_check(self.store, OWNER, job["check_id"], 5)
                self.assertEqual(result["status"], "completed")
                return job["check_id"]

            oldest = await finish()
            newest = await finish()
            with self.assertRaisesRegex(Fault, "unavailable"):
                await get_check(self.store, OWNER, oldest, 0)
            with (
                patch("bridge.workspace_check.CHECK_TTL_SECONDS", 0),
                self.assertRaisesRegex(Fault, "unavailable"),
            ):
                await get_check(self.store, OWNER, newest, 0)

    def test_new_command_families_accept_only_safe_arguments(self):
        (self.root / "escape").symlink_to(self.temp)
        for cmd in (
            "npx eslint --quiet src",
            "npx vitest run tests/sample.ts",
            "go test -race ./...",
            "cargo check --all-targets",
            "cargo test --workspace",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(allowed_argv(self.root, cmd, ()), cmd.split())
        for cmd in (
            "npx vite run",
            "npx eslint --fix",
            "npx eslint --config=../cfg",
            "npx vitest run --config /tmp/config",
            "npx eslint 'a|b'",
            "go test -exec sh",
            "go test all",
            "go test ./escape/x",
            "cargo check --config=x",
            "cargo test --manifest-path=../Cargo.toml",
            "cargo test ~/outside",
            "cargo test x && touch marker",
        ):
            with self.subTest(cmd=cmd), self.assertRaises(Fault):
                allowed_argv(self.root, cmd, ())

    async def test_lane_validation_precedes_every_launch(self):
        config = self.root / ".gptjimi.json"
        lanes = {"one": "pytest", "two": "sh", "three": "ruff check; echo nope"}
        config.write_text(json.dumps({"checks": lanes}))
        with patch("bridge.workspace_check.execute_check") as launch:
            for args in (
                {},
                {"all_lanes": True},
                {"lanes": ["one", "two"]},
                {"lanes": ["one", "three"]},
                {"lanes": ["missing"]},
                {"lanes": []},
                {"command": "pytest", "all_lanes": True},
                {"command": "pytest", "lanes": []},
                {"lanes": ["one"], "all_lanes": True},
                {"lanes": ["one", "one"]},
            ):
                with self.subTest(args=args), self.assertRaisesRegex(Fault, "invalid"):
                    await run_check(self.store, OWNER, **args)
            config.write_text(
                json.dumps({"checks": {str(i): "pytest" for i in range(9)}})
            )
            with self.assertRaisesRegex(Fault, "invalid"):
                await run_check(self.store, OWNER, all_lanes=True)
            nested = self.root / "lib"
            nested.mkdir()
            self.store.add_workspace(nested)
            self.store.set_workspace_mode(nested, "ro")
            with self.assertRaisesRegex(Fault, "workspace_read_only"):
                await run_check(self.store, OWNER, lanes=["1"])
            with self.assertRaisesRegex(Fault, "unavailable"):
                await run_check(self.store, "visitor", lanes=["1"])
            launch.assert_not_called()

    async def test_concurrent_lanes_bound_and_order(self):
        commands = {f"lane{i}": f"pytest test{i}" for i in range(7)}
        (self.root / ".gemini-devkit.json").write_text(
            json.dumps({"verify_lanes": commands})
        )
        in_flight = peak = 0
        four_started = asyncio.Event()

        async def execute(root, argv, timeout):
            nonlocal in_flight, peak
            self.assertEqual((root, timeout), (self.root, 3))
            in_flight += 1
            peak = max(peak, in_flight)
            if in_flight == 4:
                four_started.set()
            try:
                await asyncio.wait_for(four_started.wait(), 2)
                if argv[-1] == "test1":
                    raise Fault("check_unavailable", "Missing executable")
                return {
                    "exit_code": 0,
                    "stdout": argv[-1],
                    "stderr": "",
                    "timed_out": argv[-1] == "test2",
                    "duration_ms": 1,
                }
            finally:
                in_flight -= 1

        names = list(reversed(commands))
        with patch("bridge.workspace_check.execute_check", side_effect=execute):
            report = await run_check(self.store, OWNER, lanes=names, timeout_seconds=3)
        self.assertEqual(peak, 4)
        self.assertEqual(report["workspace"], str(self.root))
        self.assertEqual(report["config_file"], ".gemini-devkit.json")
        self.assertFalse(report["ok"])
        self.assertEqual([r["lane"] for r in report["results"]], names)
        failed = [r for r in report["results"] if not r["ok"]]
        self.assertEqual([r["lane"] for r in failed], ["lane2", "lane1"])
        self.assertTrue(failed[0]["timed_out"])
        self.assertEqual(failed[1]["stderr"], "Missing executable")

    async def test_queued_lanes_recheck_writable_mode(self):
        (self.root / ".gptjimi.json").write_text(
            json.dumps(
                {
                    "checks": {str(i): "pytest" for i in range(5)},
                }
            )
        )
        started = 0
        first_wave = asyncio.Event()

        async def execute(*args):
            nonlocal started
            started += 1
            if started == 4:
                self.store.set_workspace_mode(self.root, "ro")
                first_wave.set()
            await asyncio.wait_for(first_wave.wait(), 2)
            return {
                "exit_code": 0,
                "duration_ms": 1,
                "timed_out": False,
                "stdout": "",
                "stderr": "",
            }

        with patch("bridge.workspace_check.execute_check", side_effect=execute):
            report = await run_check(self.store, OWNER, all_lanes=True)
        self.assertEqual(started, 4)
        self.assertFalse(report["ok"])
        self.assertIsNone(report["results"][-1]["exit_code"])

    def test_python_symbol_edits_include_decorators_and_preserve_lines(self):
        source = (
            "# header\r\n@outer\r\nclass A:\r\n    @staticmethod\r\n"
            "    async def run():\r\n        return 1\r\n\r\n"
            "class B:\r\n    def run(self): pass\r\n\r\n"
            "@decorator\r\ndef last(): pass"
        )
        self.write("sample.py", source)
        path = self.root / "sample.py"
        ino = path.stat().st_ino
        edits = [
            {"symbol": "A.run", "replacement": "    def run(self): return 2"},
            {"symbol": "B", "op": "insert_before", "replacement": "# before B"},
            {"symbol": "B.run", "op": "insert_after", "replacement": "    alias = run"},
            {"symbol": "last", "op": "delete"},
        ]
        change_file(self.store, OWNER, path.name, None, None, edits=edits)
        self.assertNotEqual(path.stat().st_ino, ino)
        self.assertEqual(
            path.read_bytes().decode(),
            "# header\r\n@outer\r\nclass A:\r\n    def run(self): return 2\r\n\r\n"
            "# before B\r\nclass B:\r\n    def run(self): pass\r\n    alias = run\r\n\r\n",
        )
        for edits, error in (
            ([{"symbol": "run", "op": "delete"}], r"edit_mismatch.*A.run.*B.run"),
            ([{"symbol": "missing", "replacement": ""}], r"edit_mismatch.*A.run"),
            (
                [
                    {"symbol": "A", "op": "delete"},
                    {"target": "return 2", "replacement": "X"},
                ],
                "edit_overlap",
            ),
            ([{"symbol": "A", "op": "invalid", "replacement": ""}], "invalid"),
        ):
            before = path.stat().st_ino
            with self.assertRaisesRegex(Fault, error):
                change_file(self.store, OWNER, path.name, None, None, edits=edits)
            self.assertEqual(path.stat().st_ino, before)
        symbols = "".join(f"def item{i}(): pass\n" for i in range(25))
        with self.assertRaises(Fault) as mismatch:
            apply_edits(symbols, [{"symbol": "missing", "op": "delete"}], "s.py")
        self.assertIn("item19", mismatch.exception.action)
        self.assertNotIn("item20", mismatch.exception.action)

    def test_js_ts_symbol_edits_skip_literals_and_comments(self):
        source = (
            "/* export class Fake {} */\n"
            'export async function run(arg = { msg: "}" }) {\n'
            "  // } const fake = () => {\n"
            "  if (arg) { return '{'; }\n"
            "}\n"
            "export const test = (x: number): number => { /* } */ return x; };\n"
            "export class Foo {\n  static getValue() { return `{`; }\n}\n"
            'const tail = "function ghost() {}";\n'
        )
        for suffix in ("ts", "tsx", "js", "jsx", "mjs", "cjs"):
            with self.subTest(suffix=suffix):
                result = apply_edits(
                    source,
                    [
                        {"symbol": "test", "replacement": "const test = 2;"},
                        {
                            "symbol": "Foo.getValue",
                            "op": "insert_before",
                            "replacement": "  // method",
                        },
                        {"symbol": "run", "op": "delete"},
                        {
                            "symbol": "Foo",
                            "op": "insert_after",
                            "replacement": "// after",
                        },
                    ],
                    "sample." + suffix,
                )
                self.assertEqual(
                    result,
                    "/* export class Fake {} */\nconst test = 2;\n"
                    "export class Foo {\n  // method\n  static getValue() { return `{`; }\n"
                    '}\n// after\nconst tail = "function ghost() {}";\n',
                )
        with self.assertRaisesRegex(Fault, "edit_mismatch.*run, test, Foo"):
            apply_edits(source, [{"symbol": "ghost", "op": "delete"}], "script.ts")
        with self.assertRaisesRegex(Fault, "edit_mismatch"):
            apply_edits(
                source + "function run() {}",
                [{"symbol": "run", "op": "delete"}],
                "script.js",
            )
        self.assertEqual(
            apply_edits(
                "class A {} class B {}", [{"symbol": "A", "op": "delete"}], "a.js"
            ),
            " class B {}",
        )

    def test_typescript_declaration_boundaries(self):
        source = (
            "declare const STATE: string\n"
            "export const size = (v: T): number => v.length;\n"
            "function pick<T>(v: T): {v:T} { return {v}; }\n"
            "const regex = () => /}/.test('}');\n"
            "class Obj { field = function nested() {};\n  method() { return 1; }\n}\n"
        )
        edits = [
            {"symbol": name, "op": "delete"}
            for name in ("size", "pick", "regex", "Obj.method")
        ]
        self.assertEqual(
            apply_edits(source, edits, "a.ts"),
            "declare const STATE: string\nclass Obj { field = function nested() {};\n}\n",
        )
        for name in ("STATE", "nested"):
            with self.assertRaisesRegex(Fault, "edit_mismatch"):
                apply_edits(source, [{"symbol": name, "op": "delete"}], "a.ts")

    def test_original_anchor_offsets_and_atomic_mismatch(self):
        source = "begin [x] end\n"
        edits = [
            {"anchor_before": "[", "anchor_after": "]", "replacement": "1"},
            {"anchor_after": "begin", "op": "insert_before", "replacement": "x "},
            {"anchor_before": "end", "op": "insert_after", "replacement": "!"},
            {"target": "begin", "replacement": "start"},
        ]
        self.assertEqual(apply_edits(source, edits), "x start [1] end!\n")
        self.write("doc", source)
        file = self.root / "doc"
        before = file.stat()
        for bad, error in (
            ({"anchor_before": "missing", "anchor_after": "]"}, "edit_mismatch"),
            ({"anchor_before": " ", "anchor_after": "]"}, "edit_mismatch"),
            ({"anchor_before": "]", "anchor_after": "["}, "edit_mismatch"),
            ({"anchor_before": "begin", "anchor_after": "end"}, "edit_overlap"),
            ({"anchor_before": "[", "op": "insert_before"}, "invalid"),
        ):
            with self.subTest(bad=bad), self.assertRaises(Fault) as failure:
                change_file(
                    self.store,
                    OWNER,
                    file.name,
                    None,
                    None,
                    edits=[*edits, {**bad, "replacement": "BAD"}],
                )
            self.assertEqual(failure.exception.code, error)
            if error == "edit_mismatch":
                self.assertIn("1: begin [x] end", failure.exception.action)
            self.assertEqual(file.stat().st_ino, before.st_ino)
            self.assertEqual(file.read_text(), source)

    async def test_stdio_new_workspace_tools_roundtrip(self):
        self.write("module.py", "def hello():\n    return 'old'\n")
        self.write("rules/testing/SKILL.md", "# Testing guide")
        self.write("AGENTS.md", "Run checks")
        self.write(
            "test_fixture.py",
            "import unittest\nclass Fixture(unittest.TestCase):\n    def test_check(self): pass\n",
        )
        (self.root / ".venv/bin").mkdir(parents=True)
        (self.root / ".venv/bin/python").symlink_to(Path(sys.executable).resolve())
        command = ".venv/bin/python -m unittest test_fixture"
        (self.root / ".gptjimi.json").write_text(
            json.dumps(
                {
                    "skill_roots": ["rules"],
                    "verify_lanes": {"tests": "sh"},
                    "checks": {"tests": command, "missing": command + "_absent"},
                }
            )
        )
        config = self.temp / "mcp.toml"
        config.write_text(f'workspace="{self.root}"\nstate="{self.temp}/state"')
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "bridge.cli", "--config", str(config), "stdio"],
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()

            async def call(name, args):
                reply = await session.call_tool(name, args)
                self.assertFalse(reply.isError, reply.content)
                return json.loads(reply.content[0].text)

            info = await call("workspace_inspect", {"skill_keyword": "testing"})
            self.assertEqual(info["skills"][0]["name"], "testing")
            self.assertEqual(info["rules"][0]["preview"], "Run checks")
            await call(
                "workspace_edit_file",
                {
                    "path": "module.py",
                    "edits": [
                        {"symbol": "hello", "replacement": "def hello(): return 'new'"},
                    ],
                },
            )
            await call(
                "workspace_edit_file",
                {
                    "path": "module.py",
                    "edits": [
                        {
                            "anchor_before": "return '",
                            "anchor_after": "'\n",
                            "replacement": "verified",
                        },
                    ],
                },
            )
            report = await call(
                "workspace_read_slices",
                {"slices": [{"path": "module.py", "symbol": "hello"}]},
            )
            self.assertEqual(
                report["slices"][0]["text"], "1: def hello(): return 'verified'"
            )
            report = await call("run_workspace_check", {"all_lanes": True})
            self.assertFalse(report["ok"])
            self.assertEqual([r["ok"] for r in report["results"]], [True, False])
            self.assertIn("Ran 1 test", report["results"][0]["stderr"])
            selected = await call("run_workspace_check", {"lanes": ["tests"]})
            self.assertTrue(selected["ok"])
            legacy = await call("run_workspace_check", {"command": command})
            self.assertEqual(
                set(legacy),
                {"exit_code", "duration_ms", "timed_out", "stdout", "stderr"},
            )

            background = await call(
                "run_workspace_check", {"command": command, "background": True}
            )
            self.assertEqual(background["timeout_seconds"], 180)
            finished = await call(
                "get_workspace_check",
                {"check_id": background["check_id"], "wait_seconds": 5},
            )
            self.assertEqual(finished["status"], "completed")
            self.write(
                "test_slow.py",
                "import os, time\nprint(os.getpid(), flush=True)\ntime.sleep(60)",
            )
            args = {
                "command": ".venv/bin/python -m unittest test_slow",
                "background": True,
            }
            first = await call("run_workspace_check", args)
            cancelled = await call(
                "cancel_workspace_check", {"check_id": first["check_id"]}
            )
            self.assertEqual(cancelled["status"], "cancelled")
            slow = await call("run_workspace_check", args)
            async with asyncio.timeout(5):
                while True:
                    state = await call(
                        "get_workspace_check",
                        {"check_id": slow["check_id"], "wait_seconds": 0},
                    )
                    if state["stdout"].strip():
                        pid = int(state["stdout"])
                        break
                    await asyncio.sleep(0.02)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_stateless_http_poll_and_server_shutdown(self):
        origin = "https://example.org"
        command = self.check_script(
            "import os,time\nprint(os.getpid(), flush=True)\ntime.sleep(60)"
        )
        settings = Settings(
            self.root,
            self.temp / "state",
            oauth={"issuer": origin, "resource": origin + "/mcp", "mode": "local"},
            check_commands=self.store.settings.check_commands,
        )
        store = Store(settings)
        issuer = LocalIssuer(settings)
        with issuer.transaction() as db:
            token = issuer.issue(db, "workspace-check-test").access_token
        app = make_app(create(store, remote=True), settings, store=store)
        with TestClient(
            app,
            base_url=origin,
            headers={
                "accept": "application/json, text/event-stream",
                "authorization": "Bearer " + token,
            },
        ) as client:

            def tool(name, **arguments):
                response = client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "id": 1,
                        "params": {"name": name, "arguments": arguments},
                    },
                )
                response.raise_for_status()
                result = response.json()["result"]
                self.assertFalse(result["isError"], result)
                return json.loads(result["content"][0]["text"])

            job = tool("run_workspace_check", command=command, background=True)
            self.assertEqual(job["status"], "running")
            state = tool(
                "get_workspace_check", check_id=job["check_id"], wait_seconds=1
            )
            self.assertEqual(state["status"], "running")
            pid = int(state["stdout"])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    async def test_owners_and_readonly_mcp_surface(self):
        write_tools = {
            "workspace_write_file",
            "workspace_edit_file",
            "run_workspace_check",
            "cancel_workspace_check",
        }
        mcp = create(self.store)
        tools = {t.name: t.annotations for t in await mcp.list_tools()}
        for name in write_tools:
            self.assertFalse(tools[name].readOnlyHint)
            self.assertFalse(tools[name].destructiveHint)
            self.assertFalse(tools[name].idempotentHint)
        self.assertTrue(tools["get_workspace_check"].readOnlyHint)
        self.assertTrue(tools["workspace_inspect"].readOnlyHint)
        self.assertTrue(tools["workspace_read_slices"].readOnlyHint)
        readonly = {
            t.name for t in await create(self.store, read_only=True).list_tools()
        }
        self.assertIn("get_workspace_check", readonly)
        self.assertTrue(write_tools.isdisjoint(readonly))
        self.assertIn("workspace_read_slices", readonly)
        with patch("bridge.server.auth.actor", return_value="visitor"):
            for tool, args in [
                ("workspace_write_file", {"path": "doc.md", "content": "hi"}),
                ("workspace_edit_file", {"path": "doc.md", "edits": []}),
                ("run_workspace_check", {"command": "pytest"}),
                ("get_workspace_check", {"check_id": "missing"}),
                ("cancel_workspace_check", {"check_id": "missing"}),
                ("workspace_inspect", {}),
                ("workspace_read_slices", {"slices": [{"path": "doc.md"}]}),
            ]:
                with (
                    self.subTest(tool=tool),
                    self.assertRaisesRegex(ToolError, "unavailable"),
                ):
                    await mcp.call_tool(tool, args)
        await mcp.call_tool(
            "workspace_write_file", {"path": "doc.md", "content": "hello"}
        )
        await mcp.call_tool(
            "workspace_edit_file",
            {"path": "doc.md", "edits": [{"target": "hello", "replacement": "world"}]},
        )
        self.assertEqual((self.root / "doc.md").read_text(), "world")
        self.store.set_workspace_mode(self.root, "ro")
        with self.assertRaisesRegex(ToolError, "workspace_read_only"):
            await mcp.call_tool("run_workspace_check", {"command": "pytest"})
        read = await mcp.call_tool("workspace_read", {"path": "doc.md"})
        self.assertEqual(json.loads(read[0].text)["text"], "world")
        summary = await mcp.call_tool("workspace_inspect", {})
        self.assertIn("doc.md", json.loads(summary[0].text)["tree"])


class StatelessRequests(unittest.IsolatedAsyncioTestCase):
    async def test_hanging_request_has_one_bounded_response(self):
        stopped = asyncio.Event()

        async def hang(scope, receive, send):
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=StatelessMCP(hang)),
            base_url="http://test",
        ) as client:
            with patch("bridge.web_entry.MCP_REQUEST_SECONDS", 0.03):
                response = await client.get(
                    "/mcp", headers={"Accept": "text/event-stream"}
                )
                self.assertEqual(
                    (response.status_code, response.headers["allow"]), (405, "POST")
                )
                self.assertFalse(stopped.is_set())
                response = await client.post("/mcp")
                self.assertEqual(response.status_code, 504)
                self.assertTrue(stopped.is_set())
