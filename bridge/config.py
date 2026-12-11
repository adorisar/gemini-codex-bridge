import shlex
import tomllib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .auth import OWNER_SUBJECT, principal
from .codex_models import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    normalize_codex_model,
    normalize_reasoning_effort,
)
from .domain import OWNER, Fault, require


def _folded_path(path):
    return Path(unicodedata.normalize("NFC", str(path)).casefold())


def paths_overlap(first, second):
    first, second = map(_folded_path, (first, second))
    return first.is_relative_to(second) or second.is_relative_to(first)


def match_workspace(workspaces, path_or_cwd: str | Path | None) -> Path | None:
    # Match recorded paths lexically, without probing paths from session metadata.
    if not isinstance(path_or_cwd, (str, Path)) or "\x00" in str(path_or_cwd):
        return None
    path = Path(path_or_cwd)
    if not path.is_absolute() or ".." in path.parts:
        return None
    return max(
        (root for root in workspaces if path.is_relative_to(root)),
        key=lambda root: len(root.parts),
        default=None,
    )


def resolve_workspace_arg(workspaces, workspace: str) -> Path:
    require(
        isinstance(workspace, str) and "\x00" not in workspace,
        "invalid",
        "请选择有效的登记工作区",
    )
    path = Path(workspace)
    matches = [root for root in workspaces if path == root or workspace == root.name]
    require(len(matches) <= 1, "invalid", "目录名不唯一，请使用登记的完整路径")
    require(matches, "unavailable", "请选择已登记的工作区")
    return matches[0]


@dataclass(frozen=True)
class Settings:
    workspace: Path
    state: Path
    codex: tuple[str, ...] = ("codex", "app-server")
    hikari: tuple[str, ...] = ()
    oauth: dict = field(default_factory=dict)
    port: int = 8376
    profile: str = "local-default"

    result_roots: dict = field(default_factory=dict)
    result_ffmpeg: str | None = None
    result_inspector: str | None = None
    drive_mirror_dir: Path | None = None
    drive_mirror_staging_dir: Path | None = None
    drive_mirror_keep: int = 5
    macos_notifications: bool = False
    macos_notifier: Path | None = None
    agy: tuple[str, ...] = ()
    agy_prompt_timeout_seconds: int = 3600
    codex_desktop_cli: str | None = None
    max_concurrent_runs: int = 3
    extra_workspaces: tuple[Path, ...] = ()
    desktop_queue_wake: bool = True
    default_desktop_queue: bool = False

    check_commands: tuple[str, ...] = ()
    default_codex_model: str = DEFAULT_MODEL
    default_codex_reasoning_effort: str = DEFAULT_EFFORT
    memory_server: tuple[str, ...] | None = None

    def __post_init__(self):
        try:
            model = normalize_codex_model(self.default_codex_model)
            effort = normalize_reasoning_effort(self.default_codex_reasoning_effort)
        except Fault as exc:
            raise ValueError(exc.action) from exc
        object.__setattr__(self, "default_codex_model", model or DEFAULT_MODEL)
        object.__setattr__(self, "default_codex_reasoning_effort", effort)
        if not isinstance(self.check_commands, (tuple, list)) or not all(
            isinstance(command, str) and command.isprintable() and shlex.split(command)
            for command in self.check_commands
        ):
            raise ValueError("check_commands must contain nonempty command prefixes")
        object.__setattr__(self, "check_commands", tuple(self.check_commands))

        memory = self.hikari if self.memory_server is None else self.memory_server
        if (
            not isinstance(memory, (tuple, list))
            or not all(isinstance(arg, str) and "\x00" not in arg for arg in memory)
            or (memory and not memory[0].strip())
        ):
            raise ValueError("memory_server must be an array of command arguments")
        if memory and memory[0].startswith("~"):
            memory = (str(Path(memory[0]).expanduser()), *memory[1:])
        object.__setattr__(self, "memory_server", tuple(memory))

        if not isinstance(self.agy, (tuple, list)) or not all(
            isinstance(arg, str) and "\x00" not in arg for arg in self.agy
        ):
            raise ValueError("agy must be an array of command arguments")
        agy = tuple(self.agy)
        if any(arg.split("=", 1)[0] == "--dangerously-skip-permissions" for arg in agy):
            raise ValueError("agy cannot use --dangerously-skip-permissions")
        if agy and (not agy[0].strip() or agy[1:] != ("acp", "--sandbox")):
            raise ValueError('agy must be ["<agy executable>", "acp", "--sandbox"]')
        if agy and agy[0].startswith("~"):
            agy = (str(Path(agy[0]).expanduser()), *agy[1:])
        object.__setattr__(self, "agy", agy)
        limit = self.agy_prompt_timeout_seconds
        if type(limit) is not int or not 1 <= limit <= 86400:
            raise ValueError("agy_prompt_timeout_seconds must be between 1 and 86400")
        if type(self.max_concurrent_runs) is not int or not (
            1 <= self.max_concurrent_runs <= 8
        ):
            raise ValueError("max_concurrent_runs must be between 1 and 8")
        if type(self.desktop_queue_wake) is not bool:
            raise ValueError("desktop_queue_wake must be a boolean")
        if type(self.default_desktop_queue) is not bool:
            raise ValueError("default_desktop_queue must be a boolean")
        workspace = self.workspace.resolve(strict=True)
        state = self.state.resolve()
        if not workspace.is_dir() or state.is_relative_to(workspace):
            raise ValueError(
                "Use a workspace directory and a separate private state directory."
            )
        object.__setattr__(self, "workspace", workspace)
        object.__setattr__(self, "state", state)
        if not isinstance(self.extra_workspaces, (tuple, list)):
            raise ValueError("extra_workspaces must be an array of directory paths")
        extras = {}
        for value in self.extra_workspaces:
            if not isinstance(value, (str, Path)) or not str(value).strip():
                raise ValueError("extra_workspaces must contain directory paths")
            try:
                root = Path(value).expanduser().resolve(strict=True)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError(
                    "extra_workspaces must contain existing directories"
                ) from exc
            if root == workspace:
                continue
            if not root.is_dir():
                raise ValueError("extra_workspaces must contain existing directories")
            if paths_overlap(root, state):
                raise ValueError(
                    "extra_workspaces must be separate from the state directory"
                )
            extras[root] = None
        object.__setattr__(self, "extra_workspaces", tuple(extras))
        if (command := self.codex_desktop_cli) is not None:
            if not isinstance(command, str) or "\x00" in command:
                raise ValueError(
                    "codex_desktop_cli must be an absolute executable path"
                )
            desktop_cli = Path(command).expanduser()
            if not desktop_cli.is_absolute():
                raise ValueError(
                    "codex_desktop_cli must be an absolute executable path"
                )
            desktop_cli = desktop_cli.resolve()
            if any(
                _folded_path(desktop_cli).is_relative_to(_folded_path(root))
                for root in self.workspaces
            ):
                raise ValueError(
                    "codex_desktop_cli must be installed outside the workspace"
                )
            object.__setattr__(self, "codex_desktop_cli", str(desktop_cli))
        for field_name in ("drive_mirror_dir", "drive_mirror_staging_dir"):
            value = getattr(self, field_name)
            if value is None:
                continue
            # Keep the path lexical. The publisher verifies every component by fd.
            directory = Path(value).expanduser()
            folded = _folded_path(directory)
            if (
                directory.anchor != "/"
                or ".." in directory.parts
                or any(
                    folded.is_relative_to(base) or base.is_relative_to(folded)
                    for base in map(_folded_path, (*self.workspaces, self.state))
                )
            ):
                raise ValueError(
                    f"{field_name} must be an absolute, separate directory"
                )
            object.__setattr__(self, field_name, directory)
        staging = self.drive_mirror_staging_dir
        mirror = self.drive_mirror_dir
        if staging and (
            not mirror
            or _folded_path(staging) == _folded_path(mirror)
            or staging.parent != mirror.parent
        ):
            raise ValueError(
                "Configure Drive staging as a private sibling of the mirror"
            )
        if (
            type(self.drive_mirror_keep) is not int
            or not 1 <= self.drive_mirror_keep <= 100
        ):
            raise ValueError("drive_mirror_keep must be between 1 and 100")
        if type(self.macos_notifications) is not bool:
            raise ValueError("macos_notifications must be a boolean")
        if self.macos_notifier is not None:
            notifier = Path(self.macos_notifier).expanduser()
            if not notifier.is_absolute():
                raise ValueError("macos_notifier must be an absolute executable path")
            object.__setattr__(self, "macos_notifier", notifier)

    @property
    def workspaces(self) -> tuple[Path, ...]:
        return (self.workspace, *self.extra_workspaces)

    def match_workspace(self, path_or_cwd: str | Path | None) -> Path | None:
        return match_workspace(self.workspaces, path_or_cwd)

    def resolve_workspace_arg(self, workspace: str | None) -> Path:
        if workspace in (None, ""):
            return self.workspace
        return resolve_workspace_arg(self.workspaces, workspace)

    @property
    def web_owner(self):
        if self.oauth.get("mode") == "local" and (issuer := self.oauth.get("issuer")):
            return principal(issuer.rstrip("/"), OWNER_SUBJECT)
        return None

    def is_workspace_owner(self, actor):
        return bool(actor and actor in (OWNER, self.web_owner))

    def require_executor(self, executor):
        require(
            executor != "agy" or self.agy,
            "agy_unconfigured",
            "请在本机桥接配置启用 Antigravity ACP",
        )

    @classmethod
    def load(cls, path):
        cfg = tomllib.loads(Path(path).read_text())
        return cls(
            Path(cfg["workspace"]).expanduser(),
            Path(cfg["state"]).expanduser(),
            tuple(cfg.get("codex", cls.codex)),
            tuple(cfg.get("hikari", ())),
            cfg.get("oauth", {}),
            int(cfg.get("port", 8376)),
            cfg.get("profile", "local-default"),
            cfg.get("result_roots", {}),
            cfg.get("result_ffmpeg"),
            cfg.get("result_inspector"),
            cfg.get("drive_mirror_dir"),
            cfg.get("drive_mirror_staging_dir"),
            cfg.get("drive_mirror_keep", 5),
            memory_server=cfg.get("memory_server"),
            check_commands=cfg.get("check_commands", ()),
            default_codex_model=cfg.get("default_codex_model", DEFAULT_MODEL),
            default_codex_reasoning_effort=cfg.get(
                "default_codex_reasoning_effort", DEFAULT_EFFORT
            ),
            macos_notifications=cfg.get("macos_notifications", False),
            macos_notifier=cfg.get("macos_notifier"),
            agy=cfg.get("agy", ()),
            agy_prompt_timeout_seconds=cfg.get("agy_prompt_timeout_seconds", 3600),
            codex_desktop_cli=cfg.get("codex_desktop_cli"),
            max_concurrent_runs=cfg.get("max_concurrent_runs", cls.max_concurrent_runs),
            extra_workspaces=cfg.get("extra_workspaces", ()),
            desktop_queue_wake=cfg.get("desktop_queue_wake", cls.desktop_queue_wake),
            default_desktop_queue=cfg.get(
                "default_desktop_queue", cls.default_desktop_queue
            ),
        )
