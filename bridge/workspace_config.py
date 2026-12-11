"""Read the two supported project config names without relaxing workspace path rules."""

import json
from dataclasses import dataclass, field

from .domain import Fault
from .workspace_edit import CREDENTIAL
from .workspace_paths import open_at, opened, parts, read_bytes

CONFIG_LIMIT = 64 * 1024
SKILL_ROOTS = (".agents/skills", ".claude/skills", ".cursor/skills", ".codex/skills")


@dataclass
class ProjectConfig:
    config_file: str | None = None
    skill_roots: list[str] = field(default_factory=list)
    doc_roots: list[str] = field(default_factory=list)
    checks: dict[str, str] = field(default_factory=dict)
    verify_lanes: dict[str, str] = field(default_factory=dict)

    @property
    def lanes(self):
        return self.verify_lanes | self.checks


def safe_roots(values):
    roots = []
    for path in values if isinstance(values, list) else ():
        if isinstance(path, str):
            try:
                names = parts(path)
            except Fault:
                continue
            if names and not any(map(CREDENTIAL.fullmatch, names)):
                roots.append(path)
    return roots


def commands(value):
    if not isinstance(value, dict):
        return {}
    return {k: v for k, v in value.items() if k.strip() and isinstance(v, str)}


def load_project_config(root):
    with opened(root, "", "", directory=True, skip_dataless=True) as parent:
        for name in (".gptjimi.json", ".gemini-devkit.json"):
            try:
                with open_at(parent, name, skip_dataless=True) as fd:
                    data = read_bytes(fd, CONFIG_LIMIT + 1)
                if len(data) > CONFIG_LIMIT:
                    continue
                config = json.loads(data.decode("utf-8-sig"))
            except (Fault, OSError, ValueError, RecursionError):
                continue
            if isinstance(config, dict):
                return ProjectConfig(
                    name,
                    safe_roots(config.get("skill_roots")),
                    safe_roots(config.get("doc_roots")),
                    commands(config.get("checks")),
                    commands(config.get("verify_lanes")),
                )
    return ProjectConfig()
