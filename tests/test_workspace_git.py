import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.domain import Fault
from bridge.workspace_git import workspace_diff


@unittest.skipUnless(shutil.which("git"), "requires Git")
class WorkspaceGit(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.workspace = root / "workspace"
        self.repo = self.workspace / "nested"
        self.repo.mkdir(parents=True)
        self.run_git("init", "-q", "--template=")
        (self.repo / "main.ts").write_text("original\n")
        (self.repo / ".env").write_text("hidden original\n")
        (self.repo / "signing.pem").write_text("private key original\n")
        (self.repo / "unsafe.txt").write_text("old regular file\n")
        (self.repo / "alias.txt").symlink_to(root / "alias-target")
        (self.repo / ".gitignore").write_text("build.log\n")
        self.run_git("add", ".")
        self.run_git("commit", "-qm", "baseline")
        (self.repo / "main.ts").write_text("staged\n")
        self.run_git("add", "main.ts")
        (self.repo / "main.ts").write_text("unstaged\n")
        (self.repo / "signing.pem").write_text("different key material\n")
        self.run_git("add", "signing.pem")
        (self.repo / ".env").write_text("different secret\n")
        (self.repo / "unsafe.txt").unlink()
        (root / "outside.txt").write_text("outside material\n")
        (self.repo / "unsafe.txt").symlink_to(root / "outside.txt")
        (self.repo / "alias.txt").unlink()
        (self.repo / "build.log").touch()
        (self.repo / "new.ts").touch()

    def run_git(self, *args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                "-c",
                f"core.hooksPath={os.devnull}",
                *args,
            ],
            cwd=self.repo,
            check=True,
            capture_output=True,
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )

    def test_nested_git_only_reports_safe_staged_and_unstaged_changes(self):
        # The originating Git config can install commands. The mirror never carries it.
        sentinel = self.workspace / "unexpected"
        self.run_git("config", "diff.external", f"touch {sentinel}")
        result = workspace_diff(self.workspace, "nested")
        self.assertEqual(result["repository"], "nested")
        self.assertEqual(
            result["status"].splitlines(), ["MM nested/main.ts", "?? nested/new.ts"]
        )
        self.assertIn("-original\n+staged", result["diff"])
        self.assertIn("-staged\n+unstaged", result["diff"])
        self.assertNotIn("material", result["diff"])
        self.assertNotIn("alias-target", result["diff"])
        self.assertFalse(sentinel.exists())
        self.assertFalse(result["truncated"])
        scope = workspace_diff(self.workspace, "nested/main.ts")
        self.assertEqual(scope["status"], "MM nested/main.ts")
        for path in ("", "../outside.txt", "nested/.git/index", "nested/.env"):
            with self.subTest(path=path), self.assertRaises(Fault):
                workspace_diff(self.workspace, path)

    def test_clips_diff_output_and_preserves_missing_tracked_file(self):
        (self.repo / "main.ts").write_text("lines\n" * 400)
        with patch("bridge.workspace_git.DIFF_BYTES", 128):
            result = workspace_diff(self.workspace, "nested/main.ts")
            self.assertTrue(result["truncated"])
            self.assertLessEqual(len(result["diff"].encode()), 128)
        (self.repo / "main.ts").unlink()
        diff = workspace_diff(self.workspace, "nested/main.ts")
        self.assertEqual(diff["status"], "MD nested/main.ts")
        self.assertIn("deleted file mode", diff["diff"])

    def test_skips_offloaded_tracked_file_without_reporting_it_deleted(self):
        inode = (self.repo / "main.ts").stat().st_ino
        real_open = os.open

        def guarded_open(path, flags, *args, **kwargs):
            self.assertNotEqual(path, "main.ts")
            return real_open(path, flags, *args, **kwargs)

        with (
            patch(
                "bridge.workspace_paths.is_dataless",
                side_effect=lambda s: s.st_ino == inode,
            ),
            patch.object(os, "open", side_effect=guarded_open),
        ):
            result = workspace_diff(self.workspace, "nested")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["status"], "?? nested/new.ts")
        self.assertEqual(result["diff"], "")
