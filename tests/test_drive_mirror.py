import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from bridge import drive_files
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.drive_mirror import GRACE_SECONDS, DriveMirror, Selection
from bridge.drive_publisher import DrivePublisher, publisher_lock, verify_object
from bridge.store import Store
from bridge.tasks import Tasks


class DriveMirrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bridge-drive-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.output = self.workspace / "exports"
        self.output.mkdir(parents=True)
        self.target = self.root / "CodexOutputs"
        self.target.mkdir()
        self.staging = self.root / "CodexStaging"
        self.settings = Settings(
            self.workspace,
            self.root / "state",
            oauth={"mode": "local", "issuer": "https://bridge.example"},
            drive_mirror_dir=self.target,
        )
        self.store = Store(self.settings)
        self.tasks = Tasks(self.store)
        self.task = self.tasks.create(OWNER, "Private internal title", "task")[
            "task_id"
        ]
        self.drive = DriveMirror(self.store)
        self.publisher = DrivePublisher(self.store)

    def permit(self, mode="manual"):
        return self.drive.set_policy(OWNER, self.task, mode, ["exports"], "交付")[
            "directory"
        ].split("/", 1)[1]

    def image(self, name, color="red"):
        Image.new("RGB", (8, 5), color).save(self.output / name)
        return "exports/" + name

    def enqueue(self, *paths, key=None):
        preview = self.drive.manual(OWNER, self.task, paths)
        self.assertIsNotNone(preview["confirmation"], preview)
        result = self.drive.manual(
            OWNER,
            self.task,
            paths,
            confirm=preview["confirmation"],
            request_key=key,
        )
        self.assertEqual(result["state"], "pending")
        return result["publish_id"]

    def step(self):
        with publisher_lock(self.settings):
            job = self.publisher.claim()
            self.assertIsNotNone(job)
            self.publisher.process(job)
        return self.drive.status(OWNER, self.task, job["id"])

    def archived(self, status):
        return json.loads((self.target / status["manifest_path"]).read_text())

    def assert_no_staging_in_shared(self):
        self.assertFalse(
            any(
                item.name.endswith((".stage", ".part")) or item.is_symlink()
                for item in self.target.rglob("*")
            )
        )

    def test_default_off_and_manual_preview_is_read_only(self):
        path = self.image("result.png")
        with self.assertRaisesRegex(Fault, "drive_disabled"):
            self.drive.preview(OWNER, self.task, [path])
        self.permit()
        self.tasks.grant(self.task, self.settings.web_owner, ["read"])
        with patch(
            "bridge.drive_mirror.drive_root", side_effect=AssertionError("Drive I/O")
        ):
            result = self.drive.preview(self.settings.web_owner, self.task, [path])
            self.assertEqual(result["files"][0]["path"], path)
            self.assertNotIn("confirmation", result)
        self.assertEqual(list(self.target.iterdir()), [])
        with self.store.tx(False) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM drive_publications").fetchone()[0], 0
            )

    def test_paths_links_sensitive_files_and_type_validation(self):
        self.permit()
        accepted = self.image("preview.png")
        foreign = self.root / "outside"
        foreign.mkdir()
        (foreign / "data.md").write_text("private out of scope")
        (self.output / "alias.md").symlink_to(foreign / "data.md")
        (self.output / "aliasdir").symlink_to(foreign)
        os.link(foreign / "data.md", self.output / "hard.md")
        (self.output / ".env.local.md").write_text("not a deliverable")
        (self.output / "private.pem").touch()
        (self.output / "puppet.cmo3").touch()
        (self.output / "fake.png").write_text("not an image")
        (self.output / "binary.md").write_bytes(b"\xc3\x00")
        (self.output / "node_modules").mkdir()
        (self.output / "node_modules" / "dep.md").touch()
        (self.workspace / "other.md").write_text("not a delivery")
        cases = [
            (accepted, None),
            ("exports/alias.md", "file_unavailable"),
            ("exports/aliasdir/data.md", "file_unavailable"),
            ("exports/hard.md", "file_unavailable"),
            ("exports/puppet.cmo3", "file_type"),
            ("exports/fake.png", "file_type"),
            ("exports/binary.md", "file_type"),
            ("other.md", "outside_delivery_root"),
            ("exports/../other.md", "path_blocked"),
            ("exports/private.pem", "path_blocked"),
            ("exports/.env.local.md", "path_blocked"),
            ("exports/node_modules/dep.md", "path_blocked"),
            (str(foreign / "data.md"), "path_blocked"),
        ]
        preview = self.drive.manual(OWNER, self.task, [path for path, _ in cases])
        self.assertEqual([f["path"] for f in preview["files"]], [accepted])
        self.assertEqual(
            [entry["reason"] for entry in preview["skipped"]],
            [reason for _, reason in cases if reason],
        )

    def test_size_limits_and_explicit_large_video(self):
        self.permit()
        large_image = self.image("large.png")
        with (self.workspace / large_image).open("r+b") as image:
            image.truncate(drive_files.LIMITS[".png"] + 1)
        videos = ["exports/big.mp4", "exports/big.mov"]
        for name in videos:
            with (self.workspace / name).open("wb") as file:
                file.write(b"\0\0\0\x10ftypisom\0\0\0\0")
                file.truncate(drive_files.LIMITS[".mp4"] + 1)
        self.assertEqual(
            [
                s["reason"]
                for s in self.drive.preview(OWNER, self.task, [large_image, *videos])[
                    "skipped"
                ]
            ],
            ["size_limit"] * 3,
        )
        approved = self.drive.preview(OWNER, self.task, videos, large_video=True)
        self.assertEqual([f["path"] for f in approved["files"]], videos[:1])
        self.assertEqual(approved["skipped"][0]["reason"], "large_video_limit")
        count = self.drive.preview(
            OWNER, self.task, [self.image(f"{i}.png") for i in range(21)]
        )
        self.assertEqual(len(count["files"]), 20)
        self.assertEqual(count["skipped"][0]["reason"], "batch_limit")
        sizes = Selection()
        for i in range(3):
            sizes.consider(
                {
                    "kind": "workspace",
                    "name": f"{i}.mp4",
                    "bytes": 100 * drive_files.MIB,
                }
            )
        self.assertEqual(sizes.total, 200 * drive_files.MIB)
        self.assertEqual(sizes.skipped[0]["reason"], "batch_limit")

    def test_confirmation_cannot_follow_replacements(self):
        self.permit()
        path = self.image("approved.png")
        preview = self.drive.manual(OWNER, self.task, [path])
        self.image("replacement.png", "blue")
        (self.output / "replacement.png").replace(self.workspace / path)
        with self.assertRaisesRegex(Fault, "stale_preview"):
            self.drive.manual(OWNER, self.task, [path], confirm=preview["confirmation"])
        job = self.enqueue(path)
        staged_change = self.image("changed-again.png", "green")
        (self.workspace / staged_change).replace(self.workspace / path)
        status = self.step()
        self.assertEqual(status["publish_id"], job)
        self.assertEqual(
            (status["state"], status["error"]), ("failed", "source_changed")
        )
        self.assertEqual(list(self.target.iterdir()), [])
        with self.assertRaisesRegex(Fault, "source_changed"):
            self.drive.retry(OWNER, job)

    def test_policy_and_destination_are_pinned(self):
        self.permit()
        path = self.image("delivered.png")
        self.enqueue(path)
        self.drive.set_policy(OWNER, self.task, "off")
        self.assertEqual(self.step()["error"], "policy_changed")
        self.permit()
        self.enqueue(path)
        self.target.rename(self.root / "previous-mount")
        self.target.mkdir()
        self.assertEqual(self.step()["error"], "destination_changed")
        self.assertEqual(list(self.target.iterdir()), [])

    def test_approved_remount_advances_the_verified_latest_pointer(self):
        slug = self.permit()
        first = self.enqueue(self.image("old.png"))
        self.assertEqual(self.step()["state"], "local_ready")
        moved = self.target.rename(self.root / "previous-mount")
        shutil.copytree(moved, self.target)
        self.permit()
        second = self.enqueue(self.image("new.png", "blue"))
        self.assertEqual(self.step()["state"], "local_ready")
        self.assertIn(first, (moved / slug / "latest.md").read_text())
        self.assertIn(second, (self.target / slug / "latest.md").read_text())

    def test_auto_delivery_roots_are_exclusive(self):
        self.permit("auto")
        nested = self.output / "nested"
        nested.mkdir()
        other = self.tasks.create(OWNER, "another task", "other")["task_id"]
        with self.assertRaisesRegex(Fault, "root_conflict"):
            self.drive.set_policy(OWNER, other, "manual", ["exports/nested"])

    def test_destination_directory_link_and_staging_alias_are_rejected(self):
        slug = self.permit()
        path = self.image("deliverable.png")
        self.enqueue(path)
        outside = self.root / "outside"
        outside.mkdir()
        (self.target / slug).symlink_to(outside)
        self.assertEqual(self.step()["error"], "destination_conflict")
        self.assertEqual(list(outside.iterdir()), [])
        with self.assertRaises(ValueError):
            replace(
                self.settings,
                drive_mirror_staging_dir=self.target.with_name("codexoutputs"),
            )
        with self.assertRaises(ValueError):
            replace(self.settings, drive_mirror_dir=self.workspace / "unsafe")

    def test_private_workspace_preview_and_manual_publication_access(self):
        self.tasks.bind(OWNER, self.task, 0, "fixture-thread", "bind")
        self.permit()
        path = self.image("private.png")
        remote = self.settings.web_owner
        self.tasks.grant(self.task, remote, ["read"])
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.drive.preview(remote, self.task, [path])
        self.tasks.grant(self.task, remote, ["private_history"])
        self.assertTrue(self.drive.preview(remote, self.task, [path])["private"])
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.drive.manual(remote, self.task, [path])
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.drive.set_policy(remote, self.task, "auto", ["exports"])
        ident = self.enqueue(path)
        self.assertEqual(self.step()["state"], "local_ready")
        self.tasks.grant(self.task, remote, ["read"])
        with self.assertRaisesRegex(Fault, "unavailable"):
            self.drive.status(remote, self.task, ident)

    def test_sha_dedupe_and_latest_is_monotonic_when_an_older_job_finishes_late(self):
        slug = self.permit()
        first_path = self.image("first.png")
        second_path = self.image("second.png")
        old = self.enqueue(first_path)
        self.assertEqual(self.enqueue(first_path), old)
        new = self.enqueue(second_path)
        with self.store.tx() as db:
            db.execute(
                "UPDATE drive_publications SET state='retry_wait',retry_at=? WHERE id=?",
                (time.time() + 600, old),
            )
        latest = self.step()
        self.assertEqual(latest["publish_id"], new)
        self.drive.retry(OWNER, old)
        older = self.step()
        self.assertEqual(older["publish_id"], old)
        new_file, old_file = (self.archived(s)["files"][0] for s in (latest, older))
        self.assertEqual(new_file["path"], old_file["path"])
        self.assertEqual(new_file["sha256"], old_file["sha256"])
        self.assertEqual(old_file["name"], "first.png")
        files = list((self.target / slug / "files").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(
            files[0].read_bytes(), (self.workspace / first_path).read_bytes()
        )
        pointer = (self.target / slug / "latest.md").read_text()
        self.assertIn(new, pointer)
        self.assertNotIn(old, pointer)
        self.assertNotIn(str(self.workspace), json.dumps(self.archived(latest)))
        self.assert_no_staging_in_shared()

    def test_cross_volume_retries_and_private_fallback_leaves_shared_files_complete(
        self,
    ):
        self.settings = replace(self.settings, drive_mirror_staging_dir=self.staging)
        self.store = Store(self.settings)
        self.drive = DriveMirror(self.store)
        self.publisher = DrivePublisher(self.store)
        self.permit()
        path = self.image("screenshot.png")
        ident = self.enqueue(path)
        rename = drive_files.rename_exclusive

        def other_volume(source, src, name, dst):
            if (
                self.staging.is_dir()
                and os.fstat(src).st_ino == self.staging.stat().st_ino
            ):
                self.assertTrue(source.endswith(".stage"))
                self.assert_no_staging_in_shared()
                return rename(source, src, name, dst)
            raise OSError(errno.EXDEV, "cross volume")

        with patch.object(drive_files, "rename_exclusive", side_effect=other_volume):
            delayed = self.step()
            self.assertEqual(delayed["state"], "retry_wait")
            self.assertGreater(delayed["retry_at"], time.time())
            self.assertEqual([p for p in self.target.rglob("*") if p.is_file()], [])
            self.staging.mkdir()
            self.drive.retry(OWNER, ident)
            done = self.step()
        self.assertEqual((done["publish_id"], done["state"]), (ident, "local_ready"))
        self.assertEqual(list(self.staging.iterdir()), [])
        asset = self.archived(done)["files"][0]
        self.assertEqual(
            asset["sha256"],
            hashlib.sha256((self.workspace / path).read_bytes()).hexdigest(),
        )
        self.assert_no_staging_in_shared()

    def test_interrupted_rename_adopts_matching_copy_without_duplicate(self):
        slug = self.permit()
        ident = self.enqueue(self.image("red.png"))

        def lost_receipt(*args, **kwargs):
            result = verify_object(*args, **kwargs)
            if result:
                raise RuntimeError("simulated crash after rename")
            return result

        with patch("bridge.drive_publisher.verify_object", side_effect=lost_receipt):
            with self.assertRaises(RuntimeError):
                self.step()
        files = list((self.target / slug / "files").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(
            self.drive.status(OWNER, self.task, ident)["state"], "publishing"
        )
        with publisher_lock(self.settings):
            self.publisher.recover()
        self.drive.retry(OWNER, ident)
        self.assertEqual(self.step()["state"], "local_ready")
        self.assertEqual(files, list((self.target / slug / "files").iterdir()))
        with self.store.tx(False) as db:
            self.assertEqual(
                db.execute("SELECT owned FROM drive_objects").fetchone()[0], 0
            )

    def test_conflicting_destination_bytes_are_never_overwritten(self):
        self.permit()
        self.enqueue(self.image("first.png"))
        ready = self.step()
        target = self.target / ready["files"][0]["path"]
        unrelated = b"x" * target.stat().st_size
        target.write_bytes(unrelated)
        self.enqueue(self.image("second.png"))
        status = self.step()
        self.assertEqual(status["error"], "destination_conflict")
        self.assertEqual(target.read_bytes(), unrelated)

    def test_timeout_reaps_child_before_retry(self):
        self.permit()
        self.enqueue(self.image("candidate.png"))
        proc = MagicMock()
        proc.wait.side_effect = [subprocess.TimeoutExpired("publisher", 600), 0]
        with publisher_lock(self.settings) as lock:
            job = self.publisher.claim()
            with patch(
                "bridge.drive_publisher.subprocess.Popen", return_value=proc
            ) as popen:
                self.publisher.run_child(self.root / "fixture.toml", job, lock)
                self.assertEqual(popen.call_args.kwargs["pass_fds"], (lock,))
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)
        status = self.drive.status(OWNER, self.task, job["id"])
        self.assertEqual(
            (status["state"], status["error"]), ("retry_wait", "drive_timeout")
        )

    def test_prune_keeps_latest_pins_and_shared_objects(self):
        self.settings = replace(self.settings, drive_mirror_keep=2)
        self.store = Store(self.settings)
        self.drive = DriveMirror(self.store)
        self.publisher = DrivePublisher(self.store)
        slug = self.permit()
        originals, releases = [], []
        for i, color in enumerate(["red", "green", "gray", "yellow", "red", "blue"]):
            originals.append(self.image(f"file-{i}.png", color))
            self.enqueue(originals[-1])
            releases.append(self.step())
        old = time.time() - GRACE_SECONDS - 1
        with self.store.tx() as db:
            db.executemany(
                "UPDATE drive_publications SET ready_at=? WHERE id=?",
                [(old, release["publish_id"]) for release in releases[:3]],
            )
        self.drive.pin(OWNER, releases[2]["publish_id"])
        unfamiliar = self.target / slug / "files" / "owner-created.txt"
        unfamiliar.write_text("keep this")
        plan = self.drive.prune_preview(OWNER, self.task)
        self.assertEqual(
            {p["id"] for p in plan["publications"]},
            {r["publish_id"] for r in releases[:2]},
        )
        self.assertEqual(plan["files"], [releases[1]["files"][0]["path"]])
        self.assertTrue((self.target / plan["files"][0]).is_file())
        latest = (self.target / slug / "latest.md").read_bytes()
        with self.assertRaisesRegex(Fault, "stale_prune"):
            self.publisher.prune(OWNER, self.task, "not-the-confirmation")
        cleaned = self.publisher.prune(OWNER, self.task, plan["confirmation"])
        self.assertEqual(cleaned, {"pruned": 2, "files_removed": 1})
        for release in releases[:2]:
            self.assertFalse((self.target / release["manifest_path"]).exists())
            self.assertEqual(
                self.drive.status(OWNER, self.task, release["publish_id"])["state"],
                "pruned",
            )
        for release in releases[2:]:
            self.assertTrue((self.target / release["manifest_path"]).is_file())
            self.assertTrue((self.target / release["files"][0]["path"]).is_file())
        self.assertEqual(unfamiliar.read_text(), "keep this")
        self.assertEqual((self.target / slug / "latest.md").read_bytes(), latest)
        self.assertTrue(all((self.workspace / p).is_file() for p in originals))

    def test_prune_keeps_replaced_objects_and_their_manifest(self):
        self.settings = replace(self.settings, drive_mirror_keep=1)
        self.store = Store(self.settings)
        self.drive = DriveMirror(self.store)
        self.publisher = DrivePublisher(self.store)
        self.permit()
        self.enqueue(self.image("older.png"))
        older = self.step()
        self.enqueue(self.image("newer.png", "blue"))
        self.step()
        with self.store.tx() as db:
            db.execute(
                "UPDATE drive_publications SET ready_at=0 WHERE id=?",
                (older["publish_id"],),
            )
        plan = self.drive.prune_preview(OWNER, self.task)
        dest = self.target / older["files"][0]["path"]
        dest.write_bytes(b"externally replaced")
        with self.assertRaisesRegex(Fault, "destination_conflict"):
            self.publisher.prune(OWNER, self.task, plan["confirmation"])
        self.assertEqual(dest.read_bytes(), b"externally replaced")
        self.assertTrue((self.target / older["manifest_path"]).is_file())

    def test_cli_preview_confirm_and_independent_publisher(self):
        config = self.root / "config.toml"
        config.write_text(
            f'workspace = "{self.workspace}"\nstate = "{self.settings.state}"\n'
            f'drive_mirror_dir = "{self.target}"\n'
        )
        path = self.image("real-cli.png")

        def cli(*args):
            return json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-m",
                        "bridge.cli",
                        "--config",
                        str(config),
                        *args,
                    ]
                )
            )

        cli("drive-policy", self.task, "manual", "--root", "exports")
        cmd = ("drive-publish", self.task, "--path", path)
        preview = cli(*cmd)
        result = cli(*cmd, "--confirm", preview["confirmation"])
        self.assertEqual(result["state"], "pending")
        published = cli("drive-publisher", "--once")
        self.assertEqual(published["state"], "local_ready")
        self.assertEqual(
            cli("drive-status", self.task, result["publish_id"]), published
        )
        self.assertEqual(cli("drive-prune", self.task)["publications"], [])
        self.assertEqual(cli("drive-publisher", "--once"), {"state": "idle"})
