import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_workflow import FixtureExecutor

from bridge import assets
from bridge.assets import AssetPlan
from bridge.attachments import Attachments
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.runs import Runs
from bridge.store import SCHEMA, Store
from bridge.tasks import Tasks
from bridge.worker import Worker


class Assets(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.workspace = base / "work"
        self.workspace.mkdir()
        self.settings = Settings(self.workspace, base / "state")
        self.store = Store(self.settings)
        self.tasks = Tasks(self.store)
        self.task = self.tasks.create(OWNER, "a", "task")["task_id"]
        self.files = Attachments(self.store)

    def put(self, task, key, text=b"sample", sources=()):
        return self.files.put(
            OWNER,
            task,
            "same.md",
            "text/markdown",
            base64.b64encode(text).decode(),
            key,
            sources,
        )["attachment_id"]

    async def test_cross_task_and_private_derivations(self):
        source = self.put(self.task, "upload")
        other = self.tasks.create(OWNER, "b", "other")["task_id"]
        plan = AssetPlan.model_validate(
            {"inputs": [{"attachment_id": source, "instruction": "保留配色"}]}
        )
        with self.assertRaises(Fault):
            self.tasks.save(OWNER, other, 0, "plan", "plan", plan=True, asset_plan=plan)
        with self.assertRaises(Fault):
            self.put(other, "badparent", sources=[source])
        with self.store.tx() as db:
            db.execute("UPDATE attachments SET private=1 WHERE id=?", (source,))
        derived = self.put(self.task, "revision", sources=[source])
        self.tasks.grant(self.task, "colleague", ["plan"])
        self.assertEqual(self.tasks.get("colleague", self.task)["attachments"], [])
        with self.assertRaises(Fault):
            self.files.get("colleague", self.task, derived)
        self.tasks.grant(self.task, "colleague", ["private_history"])
        self.assertEqual(
            self.files.get("colleague", self.task, derived)["source_ids"], [source]
        )

    async def test_only_declared_regular_deliverables_are_published(self):
        spec = AssetPlan.model_validate(
            {
                "outputs": [
                    {"name": n}
                    for n in (
                        "complete.md",
                        "missing.md",
                        "link.md",
                        "hard.md",
                        "invalid.png",
                    )
                ]
            }
        )
        runs = Runs(self.store)
        worker, api = Worker(self.store), FixtureExecutor(self.settings.workspace)
        run = runs.dispatch(
            OWNER, self.task, 0, 0, "go", "produce assets", 0, asset_plan=spec
        )["run_id"]
        await worker.step(api)
        dest = assets.outdir(self.workspace, run)
        (dest / "complete.md").write_text("ready")
        (dest / "extra.md").write_text("not declared")
        (dest / "link.md").symlink_to(dest / "extra.md")
        os.link(dest / "extra.md", dest / "hard.md")
        (dest / "invalid.png").write_bytes(b"bad image")
        api.turns[run]["status"] = "completed"
        await worker.step(api)
        result = runs.get(OWNER, run)
        self.assertEqual(result["error"], "missing_deliverable")
        self.assertEqual(
            [a["name"] for a in result["report"]["attachments"]], ["complete.md"]
        )
        self.assertEqual(
            {a["name"] for a in result["report"]["attachment_errors"]},
            {"missing.md", "link.md", "hard.md", "invalid.png"},
        )
        self.assertEqual(len(self.tasks.get(OWNER, self.task)["attachments"]), 1)

    def test_manifest_is_versioned_and_retries_are_idempotent(self):
        ref = self.put(self.task, "r")

        def spec(note):
            return AssetPlan.model_validate(
                {"inputs": [{"attachment_id": ref, "instruction": note}]}
            )

        saved = self.tasks.save(
            OWNER, self.task, 0, "plan", "v1", plan=True, asset_plan=spec("target")
        )
        self.assertEqual(
            self.tasks.save(
                OWNER, self.task, 0, "plan", "v1", plan=True, asset_plan=spec("target")
            ),
            saved,
        )
        with self.assertRaises(Fault):
            self.tasks.save(
                OWNER,
                self.task,
                0,
                "plan",
                "v1",
                plan=True,
                asset_plan=spec("reference"),
            )
        self.tasks.save(
            OWNER, self.task, 1, "plan", "v2", plan=True, asset_plan=spec("reference")
        )
        self.assertNotEqual(
            self.tasks.plan(OWNER, self.task, 1)["hash"],
            self.tasks.plan(OWNER, self.task, 2)["hash"],
        )
        for bad in (
            {"outputs": [{"name": "../file.png"}]},
            {"outputs": [{"name": "a.jpg", "source_ids": [ref]}]},
            {
                "inputs": [{"attachment_id": ref, "instruction": "配色参考"}],
                "outputs": [{"name": "a.jpg"}],
            },
        ):
            with self.assertRaises(Fault):
                assets.manifest(AssetPlan.model_validate(bad))

    def test_local_import_and_v1_database(self):
        state = self.settings.state.parent / "old"
        state.mkdir(mode=0o700)
        with sqlite3.connect(state / "state.sqlite") as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO meta VALUES(?,?,?)", self.store.identity)
            db.execute(
                "INSERT INTO tasks(id,name,owner) VALUES('old','old',?)", (OWNER,)
            )
            db.execute(
                "INSERT INTO attachments VALUES('file','old','info.txt','text/plain',?,?)",
                (hashlib.sha256(b"old").hexdigest(), b"old"),
            )
        old = Store(Settings(self.workspace, state))
        self.assertEqual(Attachments(old).get(OWNER, "old", "file")["source_ids"], [])
        cfg = state.parent / "test.toml"
        cfg.write_text(f'workspace="{self.workspace}"\nstate="{state}"\n')
        local_file = state.parent / "memo.txt"
        local_file.write_text("version 2")
        command = [
            sys.executable,
            "-m",
            "bridge.cli",
            "--config",
            str(cfg),
            "add-attachment",
            "old",
            str(local_file),
            "--source",
            "file",
            "--request-key",
            "import",
        ]
        first = json.loads(subprocess.check_output(command))
        second = json.loads(subprocess.check_output(command))
        self.assertEqual(first, second)
        self.assertEqual(first["source_ids"], ["file"])
