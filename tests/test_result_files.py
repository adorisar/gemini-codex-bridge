import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from bridge import produced_files, workspace_paths
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.result_files import SEARCH_FILE_BYTES, ResultFiles
from bridge.store import Store
from bridge.tasks import Tasks


class ResultDirectory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "workspace"
        self.shared = self.root / "review"
        self.shared.mkdir(parents=True)
        self.store = Store(
            Settings(
                self.root, Path(tmp.name) / "state", result_roots={"thread-A": "review"}
            )
        )
        self.tasks = Tasks(self.store)
        self.task = self.tasks.create(OWNER, "review", "new")["task_id"]
        self.tasks.bind(OWNER, self.task, 0, "thread-A", "bind")
        self.tasks.grant(self.task, "viewer", ["history", "private_history"])
        self.files = ResultFiles(self.store)

    def test_live_files_and_binding(self):
        self.assertEqual(self.files.browse("viewer", self.task)["entries"], [])
        Image.new("RGB", (23, 12), "green").save(self.shared / "新图.png")
        entries = self.files.browse("viewer", "codex://threads/thread-A")["entries"]
        self.assertEqual(entries[0]["path"], "新图.png")
        self.assertEqual(
            self.files.view("viewer", self.task, "新图.png")[0].type, "image"
        )
        self.assertTrue(self.tasks.get("viewer", self.task)["result_files"])
        self.tasks.grant(self.task, "viewer", ["history"])
        self.assertIsNone(self.tasks.get("viewer", self.task)["result_files"])
        with self.assertRaises(Fault):
            self.files.view("viewer", self.task, "新图.png")
        self.tasks.bind(OWNER, self.task, 1, "new-thread", "rebind")
        self.assertIn(
            "review",
            [e["path"] for e in self.files.browse(OWNER, self.task)["entries"]],
        )
        with self.assertRaises(Fault):
            self.files.browse("viewer", self.task)

    def test_bounded_file_access(self):
        other = self.root / "other.txt"
        other.write_text("elsewhere")
        (self.shared / "sym.txt").symlink_to(other)
        os.link(other, self.shared / "hard.txt")
        for path in (
            "../other.txt",
            str(other),
            "sym.txt",
            "hard.txt",
            ".private.json",
        ):
            with self.subTest(path=path), self.assertRaises(Fault):
                self.files.view("viewer", self.task, path)
        content = "x" + "汉" * 5000
        (self.shared / "报告.md").write_text(content)
        first = json.loads(self.files.view("viewer", self.task, "报告.md")[0].text)
        last = json.loads(
            self.files.view(
                "viewer", self.task, "报告.md", offset=first["next_offset"]
            )[0].text
        )
        self.assertEqual(first["text"] + last["text"], content)

    def test_owner_workspace_listing_search_and_read_preserve_focus(self):
        src = self.root / "src"
        src.mkdir()
        (src / "main.py").write_text("# module\n" + "Needle 中文\n" * 208)
        (src / "needle.json").write_text("{}")
        (src / "manual.pdf").write_bytes(b"%PDF-1.7\n%Test\n")
        (src / "art.blend").touch()
        self.assertEqual(self.files.browse(OWNER, self.task)["entries"], [])
        self.assertEqual(
            [
                e["path"]
                for e in self.files.browse(OWNER, self.task, "src", scope="workspace")[
                    "entries"
                ]
            ],
            ["src/art.blend", "src/main.py", "src/manual.pdf", "src/needle.json"],
        )
        hit = self.files.search(OWNER, self.task, "needle", "src/*.py")["entries"]
        self.assertEqual(
            hit,
            [
                {
                    "path": "src/main.py",
                    "match": "text",
                    "line": 2,
                    "snippet": "Needle 中文",
                }
            ],
        )
        hit = self.files.search(OWNER, self.task, "needle", "*.json")["entries"]
        self.assertEqual(hit, [{"path": "src/needle.json", "match": "name"}])
        first = self.files.read(OWNER, self.task, "src/main.py", 1, 200)
        rest = self.files.read(
            OWNER, self.task, "src/main.py", first["next_start_line"], 400
        )
        self.assertEqual(first["text"] + rest["text"], (src / "main.py").read_text())
        self.assertIsNone(rest["next_start_line"])
        pdf = self.files.view(OWNER, self.task, "src/manual.pdf", scope="workspace")
        self.assertEqual(pdf[1].resource.mimeType, "application/pdf")
        for action in (
            lambda: self.files.browse("viewer", self.task, scope="workspace"),
            lambda: self.files.search("viewer", self.task, "needle"),
            lambda: self.files.read("viewer", self.task, "src/main.py", 1, 200),
            lambda: self.files.view(
                "viewer", self.task, "src/main.py", scope="workspace"
            ),
        ):
            with self.assertRaises(Fault):
                action()

    def test_workspace_filters_sensitive_links_and_special_files(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "ordinary.txt").write_text("blocked marker")
        (self.root / "linked_dir").symlink_to(outside, target_is_directory=True)
        (self.root / "linked.txt").symlink_to(outside / "ordinary.txt")
        os.link(outside / "ordinary.txt", self.root / "hard.txt")
        os.mkfifo(self.root / "fifo.txt")
        for name in (".git", ".venv", "node_modules", "__pycache__"):
            (self.root / name).mkdir()
            (self.root / name / "test.txt").write_text("blocked marker")
        for name in (".env", ".env.local", "tls.PEM", "api.key"):
            (self.root / name).write_text("blocked marker")
        paths = self.files.browse(OWNER, self.task, scope="workspace")["entries"]
        self.assertEqual([entry["path"] for entry in paths], ["review"])
        self.assertEqual(
            self.files.search(OWNER, self.task, "blocked marker")["entries"], []
        )
        for name in (
            "/outside.txt",
            "../outside/ordinary.txt",
            "review/../a.txt",
            ".git/test.txt",
            "node_modules/test.txt",
            ".venv/test.txt",
            "__pycache__/test.txt",
            ".env",
            ".env.local",
            "tls.PEM",
            "api.key",
            "linked_dir/ordinary.txt",
            "linked.txt",
            "hard.txt",
            "fifo.txt",
        ):
            with self.subTest(name=name), self.assertRaises(Fault):
                self.files.read(OWNER, self.task, name, 1, 200)
        with self.assertRaises(Fault):
            self.files.browse(OWNER, self.task, "linked_dir", scope="workspace")

    def test_search_limit_and_pagination(self):
        (self.root / "large.log").write_text(
            "x" * SEARCH_FILE_BYTES + "\nsecret marker"
        )
        result = self.files.search(OWNER, self.task, "secret marker")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["entries"], [])
        for i in range(51):
            (self.root / f"match-{i:02}.ts").touch()
        first = self.files.search(OWNER, self.task, "match", "*.ts")
        second = self.files.search(
            OWNER, self.task, "match", "*.ts", first["next_offset"]
        )
        self.assertEqual(first["next_offset"], 50)
        self.assertEqual(second["entries"], [{"path": "match-50.ts", "match": "name"}])
        self.assertIsNone(second["next_offset"])

    def test_unmaterialized_entries_do_not_hydrate_during_search_or_index(self):
        local = self.root / "local.md"
        local.write_text("distinctive marker")
        placeholder = self.root / "offloaded.md"
        placeholder.write_text("distinctive marker")
        directory = self.root / "offloaded-folder"
        directory.mkdir()
        (directory / "another.md").write_text("distinctive marker")
        offline = {p.stat().st_ino for p in (placeholder, directory)}
        real_open = os.open

        def guarded_open(path, flags, *args, **kwargs):
            self.assertNotIn(path, {placeholder.name, directory.name})
            return real_open(path, flags, *args, **kwargs)

        def metadata_only(path, flags, *args, **kwargs):
            self.assertNotEqual(path, local.name)
            return guarded_open(path, flags, *args, **kwargs)

        with patch.object(
            workspace_paths, "is_dataless", side_effect=lambda s: s.st_ino in offline
        ):
            with patch.object(os, "open", side_effect=guarded_open):
                result = self.files.search(OWNER, self.task, "distinctive marker")
                self.assertEqual([x["path"] for x in result["entries"]], [local.name])
                self.assertTrue(result["truncated"])
                self.assertEqual(
                    self.files.search(OWNER, self.task, placeholder.name)["entries"],
                    [{"path": placeholder.name, "match": "name"}],
                )
            with patch.object(os, "open", side_effect=metadata_only):
                workspace = self.store.settings.workspace
                result = produced_files.collect(
                    workspace,
                    produced_files.capture_baseline(workspace),
                    dict.fromkeys(
                        [local.name, placeholder.name, "offloaded-folder/another.md"]
                    ),
                )
                self.assertEqual(
                    [x["path"] for x in result["produced_files"]], [local.name]
                )
                self.assertTrue(result["produced_files_truncated"])
            self.assertEqual(
                self.files.read(OWNER, self.task, placeholder.name, 1, 20)["text"],
                "distinctive marker",
            )
