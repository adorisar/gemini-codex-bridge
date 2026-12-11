import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_workflow import restore_v11_schema

from bridge.codex_models import list_codex_models, normalize_codex_model
from bridge.config import Settings
from bridge.domain import OWNER, Fault
from bridge.store import Store
from bridge.tasks import Tasks


class ConfigPaths(unittest.TestCase):
    def test_codex_defaults_from_toml_and_live_store(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "config.toml"
            base = f'workspace = "{workspace}"\nstate = "{root / "state"}"\n'
            config.write_text(base + 'default_codex_reasoning_effort = ""\n')
            self.assertEqual(Settings.load(config).default_codex_reasoning_effort, "")
            config.write_text(
                base
                + 'default_codex_model = "GPT6.2Astra"\ndefault_codex_reasoning_effort = "LOW"\n'
            )
            store = Store(Settings.load(config))
            self.assertEqual(
                store.codex_defaults(),
                {"model": "gpt-6.2-astra", "reasoning_effort": "low"},
            )
            Store(store.settings).set_codex_defaults("gpt6.2sol", "XHIGH")
            self.assertEqual(
                store.codex_defaults(),
                {"model": "gpt-6.2-sol", "reasoning_effort": "xhigh"},
            )
            with self.assertRaisesRegex(Fault, "invalid"):
                store.set_codex_defaults("custom", "turbo")
            config.write_text(base + 'default_codex_reasoning_effort = "turbo"\n')
            with self.assertRaises(ValueError):
                Settings.load(config)

    def test_model_catalog_fallback_and_custom_slugs(self):
        self.assertEqual(normalize_codex_model("gpt6.2sol"), "gpt-6.2-sol")
        self.assertEqual(normalize_codex_model("org/Custom-2"), "org/Custom-2")
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            cache = root / "models_cache.json"
            for contents in (None, "{", "null", '{"models":{}}'):
                if contents is not None:
                    cache.write_text(contents)
                self.assertIn("gpt-6.2-sol", list_codex_models(root))
            cache.write_text(
                json.dumps(
                    {
                        "models": [
                            None,
                            {"slug": "custom"},
                            {"slug": "custom"},
                            {"slug": "hidden", "visibility": "hide"},
                        ]
                    }
                )
            )
            self.assertEqual(list_codex_models(root), ["custom"])

    def test_v9_migration_persists_custom_workspaces_and_preserves_existing_tasks(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            main, custom = root / "main", root / "custom"
            main.mkdir()
            custom.mkdir()
            settings = Settings(main, root / "state")
            old = Store(settings)
            task = Tasks(old).create(OWNER, "existing", "create")["task_id"]
            with old.tx() as db:
                restore_v11_schema(db)
                db.execute("ALTER TABLE tasks DROP COLUMN workspace")
                db.execute("DROP TABLE custom_workspaces")
                db.execute("PRAGMA user_version=9")

            migrated = Store(settings)
            migrated.add_workspace(custom)
            other = Store(settings)
            self.assertEqual(other.workspaces, (main, custom))
            self.assertEqual(Tasks(other).get(OWNER, task)["name"], "existing")
            with other.tx(False) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 17)
                self.assertRegex(
                    db.execute("SELECT created_at FROM custom_workspaces").fetchone()[
                        0
                    ],
                    r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$",
                )
            custom.rmdir()
            migrated.remove_workspace(custom)
            self.assertEqual(other.workspaces, (main,))

    def test_extra_workspaces_are_canonical_and_preserve_the_existing_database(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            main = root / "main"
            extra = root / "extra"
            nested = extra / "nested"
            nested.mkdir(parents=True)
            main.mkdir()
            alias = root / "alias"
            alias.symlink_to(extra)
            config = root / "config.toml"
            base = f'workspace = "{main}"\nstate = "{root / "state"}"\n'
            config.write_text(base)
            original = Settings.load(config)
            self.assertEqual(original.workspaces, (main,))
            old = Store(original)
            task = Tasks(old).create(OWNER, "old task", "create")["task_id"]
            Tasks(old).bind(OWNER, task, 0, "old-thread", "bind")

            config.write_text(
                base
                + f"extra_workspaces = {json.dumps(list(map(str, (extra, alias, main, nested))))}\n"
            )
            settings = Settings.load(config)
            self.assertEqual(settings.extra_workspaces, (extra, nested))
            self.assertEqual(settings.workspaces, (main, extra, nested))
            self.assertEqual(settings.match_workspace(nested / "pkg"), nested)
            self.assertEqual(settings.match_workspace(str(extra / "pkg")), extra)
            self.assertIsNone(settings.match_workspace(root / "elsewhere"))
            self.assertIsNone(settings.match_workspace(extra / ".." / "state"))
            self.assertIsNone(settings.match_workspace("extra"))
            for parameter, expected in (
                (None, main),
                ("", main),
                ("extra", extra),
                (str(nested), nested),
            ):
                self.assertEqual(settings.resolve_workspace_arg(parameter), expected)
            with self.assertRaisesRegex(Fault, "unavailable"):
                settings.resolve_workspace_arg(str(extra / "pkg"))

            updated = Store(settings)
            self.assertEqual(updated.identity, old.identity)
            self.assertEqual(
                Tasks(updated).get(OWNER, "codex://threads/old-thread")["task_id"], task
            )
            tasks = Tasks(updated)
            new = tasks.create(OWNER, "extra task", "extra", workspace=extra.name)
            self.assertEqual(tasks.get(OWNER, new["task_id"])["workspace"], str(extra))
            with updated.tx(False) as db:
                self.assertEqual(
                    tuple(db.execute("SELECT * FROM meta").fetchone()), old.identity
                )
            self.assertEqual(Store(original).identity, updated.identity)
            with self.assertRaisesRegex(Fault, "profile_mismatch"):
                Store(Settings(extra, settings.state))

    def test_rejects_invalid_extra_paths_and_ambiguous_names(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            main = root / "first" / "project"
            extra = root / "second" / "project"
            state = root / "private" / "state"
            for directory in (main, extra, state / "child"):
                directory.mkdir(parents=True)
            file = root / "file"
            file.touch()
            path = root / "config.toml"
            base = f'workspace = "{main}"\nstate = "{state}"\n'
            for invalid in (
                str(extra),
                [1],
                [""],
                [str(root / "missing")],
                [str(file)],
                [str(state)],
                [str(state.parent)],
                [str(state / "child")],
            ):
                with self.subTest(invalid=invalid):
                    path.write_text(
                        base + f"extra_workspaces = {json.dumps(invalid)}\n"
                    )
                    with self.assertRaisesRegex(ValueError, "extra_workspaces"):
                        Settings.load(path)

            settings = Settings(main, state, extra_workspaces=(extra,))
            with self.assertRaisesRegex(Fault, "invalid"):
                settings.resolve_workspace_arg("project")
            self.assertEqual(settings.resolve_workspace_arg(str(extra)), extra)
            with self.assertRaisesRegex(ValueError, "outside the workspace"):
                Settings(
                    main,
                    state,
                    extra_workspaces=(extra,),
                    codex_desktop_cli=str(extra / "codex"),
                )
            with self.assertRaisesRegex(ValueError, "drive_mirror_dir"):
                Settings(
                    main,
                    state,
                    extra_workspaces=(extra,),
                    drive_mirror_dir=extra / "mirror",
                )

    def test_top_level_concurrency_default_and_bounds(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            workspace = root / "workspace"
            workspace.mkdir()
            path = root / "config.toml"
            base = f'workspace = "{workspace}"\nstate = "{root / "state"}"\n'
            path.write_text(base)
            self.assertEqual(Settings.load(path).max_concurrent_runs, 3)
            for limit in (1, 8):
                path.write_text(f"{base}max_concurrent_runs = {limit}\n")
                self.assertEqual(Settings.load(path).max_concurrent_runs, limit)
            for invalid in ("0", "9", "true", "3.0", '"3"'):
                with self.subTest(invalid=invalid):
                    path.write_text(f"{base}max_concurrent_runs = {invalid}\n")
                    with self.assertRaisesRegex(ValueError, "max_concurrent_runs"):
                        Settings.load(path)

    def test_only_resolves_local_workspace_and_state_once(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            workspace = root / "workspace"
            workspace.mkdir()
            paths = {
                "workspace": workspace,
                "state": root / "state",
                "drive_mirror_dir": root / "CloudStorage/Provider/CodexOutputs",
                "drive_mirror_staging_dir": root / "CloudStorage/Provider/Stage",
            }
            path = root / "config.toml"
            path.write_text(
                "\n".join(
                    f"{key} = {json.dumps(str(value))}" for key, value in paths.items()
                )
            )
            resolve, stat = Path.resolve, Path.stat
            calls = []

            def traced_resolve(candidate, *, strict=False):
                calls.append((candidate, strict))
                return resolve(candidate, strict=strict)

            def guarded_stat(candidate, **kwargs):
                self.assertNotIn("CloudStorage", candidate.parts)
                return stat(candidate, **kwargs)

            with (
                patch.object(Path, "resolve", traced_resolve),
                patch.object(Path, "stat", guarded_stat),
            ):
                config = Settings.load(path)
            self.assertEqual(calls, [(workspace, True), (paths["state"], False)])
            self.assertEqual(config.drive_mirror_dir, paths["drive_mirror_dir"])
            self.assertEqual(
                config.drive_mirror_staging_dir, paths["drive_mirror_staging_dir"]
            )
