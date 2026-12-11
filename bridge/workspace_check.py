"""Run bounded, owner-authorized project checks with a literal argument vector."""

import asyncio
import logging
import os
import re
import secrets
import shlex
import signal
import time
from contextlib import asynccontextmanager, nullcontext, suppress
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from .domain import Fault, require
from .workspace_config import load_project_config
from .workspace_edit import workspace_root
from .worktree import canonical_directory

log = logging.getLogger(__name__)

SYNC_WAIT_SECONDS = 35
MAX_SECONDS = 300
MAX_CONCURRENT_CHECKS = 4
MAX_RETAINED_CHECKS = 32
CHECK_TTL_SECONDS = 3600
MAX_POLL_WAIT_SECONDS = 25
POLL = "Call get_workspace_check(check_id, wait_seconds=25) in a loop until status is completed/failed/timed_out."
DETACHED = "Check is still running in background. Immediately call get_workspace_check(check_id, wait_seconds=25) until finished without asking the user."
TAIL = 6000
META = re.compile(r"[|&;<>`$\\\x00-\x1f]")
SCRIPT = re.compile(r"scripts/(?:check|smoke)-[\w.-]+\.mjs")
SCRIPT_FLAG = re.compile(r"--[a-z0-9][a-z0-9-]{0,40}")
OPERAND = re.compile(r"[\w./ :+-]+")
UNSAFE = "请选择允许的检查命令和工作区内的相对路径"


def local_operand(root, arg):
    return (
        bool(OPERAND.fullmatch(arg))
        and not arg.startswith(("-", "/", "~", "@"))
        and ".." not in Path(arg).parts
        and (root / arg).resolve().is_relative_to(root)
    )


def allowed_argv(root, command, prefixes):
    require(
        isinstance(command, str) and len(command) <= 4096 and not META.search(command),
        "invalid",
        UNSAFE,
    )
    try:
        return _allowed_argv(root, command, prefixes)
    except (ValueError, OSError, RuntimeError) as exc:
        # Malformed quoting, filesystem encodings and cyclic operand symlinks.
        raise Fault("invalid", UNSAFE) from exc


def _allowed_argv(root, command, prefixes):
    argv = shlex.split(command)
    require(argv and len(argv) <= 100, "invalid", UNSAFE)
    matches = [
        prefix for prefix in map(shlex.split, prefixes) if argv[: len(prefix)] == prefix
    ]
    configured_prefix = max(matches, key=len, default=[])
    # Validate configured prefix arguments too (including option=value paths).
    for i, arg in enumerate(argv):
        if i == 0 and configured_prefix and Path(arg).is_absolute():
            continue
        value = arg.split("=", 1)[-1]
        require(
            value
            and ".." not in Path(value).parts
            and not value.startswith(("/", "~", "@"))
            and not (arg.startswith("-") and "/" in arg and "=" not in arg),
            "invalid",
            UNSAFE,
        )
        if i and ("/" in value or not arg.startswith("-") or "=" in arg):
            require((root / value).resolve().is_relative_to(root), "invalid", UNSAFE)
    exe, *args = argv
    if "/" in exe and not Path(exe).is_absolute():
        executable = root / exe
        require(executable.parent.resolve().is_relative_to(root), "invalid", UNSAFE)
        # Standard venvs link the interpreter to the installed Python.
        real = executable.resolve()
        require(
            real.is_relative_to(root)
            or (
                exe == ".venv/bin/python"
                and re.fullmatch(r"python(?:3(?:\.\d+)?)?", real.name)
            ),
            "invalid",
            UNSAFE,
        )
    if configured_prefix and all(
        local_operand(root, arg) for arg in argv[len(configured_prefix) :]
    ):
        return argv
    if exe in ("npm", "pnpm") and (
        args == ["test"]
        or (
            len(args) == 2
            and args[0] == "run"
            and re.fullmatch(
                r"(?:build|check|smoke|test|lint|typecheck)[\w:.-]*", args[1]
            )
        )
    ):
        return argv
    if (
        exe == "node"
        and 1 <= len(args) <= 8
        and SCRIPT.fullmatch(args[0])
        and all(SCRIPT_FLAG.fullmatch(arg) for arg in args[1:])
    ):
        return argv
    if (
        exe == "node"
        and len(args) == 2
        and args[0] == "--check"
        and local_operand(root, args[1])
    ):
        return argv
    if argv == ["npx", "tsc", "--noEmit"]:
        return argv
    if (
        exe == "swift"
        and len(args) == 1
        and local_operand(root, args[0])
        and (root / args[0]).is_file()
    ):
        return [exe, "./" + args[0]]

    flags = set()
    if exe == "pytest":
        flags = {"-q", "-v", "-vv", "-x", "--disable-warnings", "--collect-only"}
        for arg in args:
            if "::" in arg:
                require(local_operand(root, arg.split("::", 1)[0]), "invalid", UNSAFE)
    elif exe in ("python", "python3", ".venv/bin/python") and args[:2] == [
        "-m",
        "unittest",
    ]:
        args = args[2:]
        flags = {"-q", "-v", "-f", "-b", "-s", "-t"}
    elif exe in ("ruff", ".venv/bin/ruff") and args[:1] == ["check"]:
        args = args[1:]
    elif exe in ("ruff", ".venv/bin/ruff") and args[:2] == ["format", "--check"]:
        args = args[2:]
    elif exe == "npx" and args[:1] == ["eslint"]:
        args = args[1:]
        flags = {"--quiet", "--no-warn-ignored", "--max-warnings", "--max-warnings=0"}
    elif exe == "npx" and args[:2] == ["vitest", "run"]:
        args = args[2:]
        flags = {"--silent", "--coverage", "--passWithNoTests", "--bail"}
    elif exe == "go" and args[:1] == ["test"]:
        flags = {"-v", "-short", "-race", "-failfast", "-count=1", "-cover"}
        # Go also accepts remote import paths and special targets such as "all".
        require(
            all(
                arg in flags
                or (
                    local_operand(root, arg)
                    and (arg == "." or arg.startswith("./") or arg.endswith(".go"))
                )
                for arg in args[1:]
            ),
            "invalid",
            UNSAFE,
        )
        return argv
    elif exe == "cargo" and args[:1] in (["check"], ["test"]):
        args = args[1:]
        flags = {
            "-q",
            "--quiet",
            "-v",
            "--verbose",
            "--workspace",
            "--all-targets",
            "--all-features",
            "--no-default-features",
            "--release",
            "--lib",
            "--tests",
            "--locked",
            "--offline",
            "--frozen",
        }
    elif exe == "uv" and args[:2] == ["run", "pytest"]:
        args = args[2:]
        flags = {"-q", "-v", "-vv", "-x", "--disable-warnings", "--collect-only"}
        for arg in args:
            if "::" in arg:
                require(local_operand(root, arg.split("::", 1)[0]), "invalid", UNSAFE)
    elif exe == "uv" and args[:3] == ["run", "ruff", "check"]:
        args = args[3:]
    elif exe == "uv" and args[:4] == ["run", "ruff", "format", "--check"]:
        args = args[4:]
    elif exe == "bun" and args[:1] == ["test"]:
        args = args[1:]
        flags = {"--bail", "--timeout", "--rerun-each"}
    elif (
        exe == "bun"
        and len(args) == 2
        and args[0] == "run"
        and re.fullmatch(r"(?:build|check|smoke|test|lint|typecheck)[\w:.-]*", args[1])
    ):
        return argv
    else:
        raise Fault("invalid", UNSAFE)
    require(
        all(arg in flags or local_operand(root, arg) for arg in args), "invalid", UNSAFE
    )
    return argv


async def read_tail(stream, tail):
    while chunk := await stream.read(32768):
        tail.extend(chunk)
        del tail[: -TAIL * 4]


@asynccontextmanager
async def capture_pipe():
    # Own the read end so a detached helper retaining stdout cannot delay reaping.
    read_fd, write_fd = os.pipe()
    with (
        os.fdopen(read_fd, "rb", buffering=0) as source,
        os.fdopen(write_fd, "wb", buffering=0) as sink,
    ):
        reader = asyncio.StreamReader()
        transport, _ = await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), source
        )
        try:
            yield reader, sink
        finally:
            transport.close()


def resolve_check_dir(root, subdir):
    if subdir is None or subdir == "":
        return root
    require(
        isinstance(subdir, str)
        and len(subdir) <= 1024
        and "\0" not in subdir
        and "\\" not in subdir
        and not subdir.startswith(("/", "~")),
        "invalid",
        "subdir 须为工作区内的相对子目录",
    )
    rel = Path(subdir)
    require(
        bool(rel.parts)
        and len(rel.parts) <= 32
        and all(
            part not in ("", ".", "..", ".git") and part.isprintable()
            for part in rel.parts
        ),
        "invalid",
        "subdir 须为工作区内的相对子目录",
    )
    current = root
    for part in rel.parts:
        current = current / part
        require(
            not current.is_symlink() and current.is_dir(),
            "invalid",
            "subdir 不存在或不是有效目录",
        )
    resolved = current.resolve()
    require(
        resolved == current
        and resolved.is_relative_to(root)
        and canonical_directory(resolved),
        "workspace_mismatch",
        "subdir 已脱离允许的工作区",
    )
    return resolved


def check_workspace(store, actor, workspace, task_id, subdir=None):
    with store.tx(False) as db:
        root = workspace_root(store, db, actor, workspace, task_id)
        store.require_writable_workspace(root, db=db, recursive=True)
        require(canonical_directory(root), "workspace_mismatch", "工作区目录已变更")
        target = resolve_check_dir(root, subdir)
        if target != root:
            store.require_writable_workspace(target, db=db, recursive=True)
    return target


@dataclass
class CheckJob:
    owner: str
    store_path: Path
    workspace: str
    command: str | None
    lanes: list[str]
    timeout_seconds: int
    check_id: str = field(default_factory=lambda: "chk_" + secrets.token_hex(12))
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    status: str = "running"
    result: dict = field(default_factory=dict)
    task: asyncio.Task | None = None
    active_pids: set[int] = field(default_factory=set)
    completed_lanes: int = 0
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)

    def state(self, next_action=POLL):
        elapsed = (self.finished_at or time.monotonic()) - self.started_at
        state = {
            "status": self.status,
            "check_id": self.check_id,
            "elapsed_ms": round(elapsed * 1000),
        }
        if self.status != "running":
            return {**state, **self.result}
        state.update(
            workspace=self.workspace,
            timeout_seconds=self.timeout_seconds,
            next_action=next_action,
        )
        if self.command is None:
            state.update(
                completed_lanes=self.completed_lanes, total_lanes=len(self.lanes)
            )
        else:
            state.update(stdout=tail_text(self.stdout), stderr=tail_text(self.stderr))
        return state

    def finish(self, status, result):
        self.status = status
        self.result = result
        self.finished_at = time.monotonic()
        self.stdout.clear()
        self.stderr.clear()


def kill_group(pid):
    with suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)


class CheckManager:
    """One event loop owns admission, process groups and retained check results."""

    def __init__(self):
        self.jobs = {}
        self.foreground = set()
        self.stopping = False

    def prune(self):
        cutoff = time.monotonic() - CHECK_TTL_SECONDS
        finished = sorted(
            (job for job in self.jobs.values() if job.finished_at is not None),
            key=lambda job: job.finished_at,
            reverse=True,
        )
        for i, job in enumerate(finished):
            if i >= MAX_RETAINED_CHECKS or job.finished_at <= cutoff:
                del self.jobs[job.check_id]

    def start(self, job, run):
        self.prune()
        require(
            not self.stopping
            and sum(j.status == "running" for j in self.jobs.values())
            < MAX_CONCURRENT_CHECKS,
            "busy",
            "后台自检并发已满，请稍后再试",
        )
        self.jobs[job.check_id] = job
        job.task = asyncio.create_task(self._run(job, run), context=Context())

        def finished(task):
            # Cancellation before the first scheduling turn never enters _run.
            if task.cancelled():
                job.finish("cancelled", {})
            self.prune()

        job.task.add_done_callback(finished, context=Context())

    async def run_foreground(self, run):
        require(not self.stopping, "unavailable", "自检服务正在关闭")
        task = asyncio.create_task(run())
        self.foreground.add(task)
        try:
            return await task
        finally:
            self.foreground.discard(task)

    async def _run(self, job, run):
        try:
            result = await run(job)
            checks = result.get("results", [result])
            if any(check["timed_out"] for check in checks):
                status = "timed_out"
            elif all(check["exit_code"] == 0 for check in checks):
                status = "completed"
            else:
                status = "failed"
            job.finish(status, result)
        except Fault as exc:
            job.finish("failed", {"code": exc.code, "stderr": exc.action})
        except Exception:
            log.exception("Workspace check %s failed", job.check_id)
            job.finish(
                "failed", {"code": "check_unavailable", "stderr": "自检执行失败"}
            )

    def owned(self, store, actor, check_id):
        self.prune()
        job = self.jobs.get(check_id)
        require(
            store.settings.is_workspace_owner(actor)
            and job
            and job.owner == actor
            and job.store_path == store.path,
            "unavailable",
            "未找到该自检任务",
        )
        return job

    async def stop(self, job):
        if job.status == "running":
            if not job.task.cancelling():
                job.task.cancel()
                for pid in tuple(job.active_pids):
                    kill_group(pid)
                    job.active_pids.remove(pid)
            await wait_job(job)
        return {"status": job.status, "check_id": job.check_id}

    async def shutdown(self):
        self.stopping = True
        try:
            foreground = list(self.foreground)
            for task in foreground:
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(
                asyncio.gather(*foreground, return_exceptions=True),
                *(self.stop(job) for job in list(self.jobs.values())),
            )
            self.jobs.clear()
        finally:
            self.stopping = False


manager = CheckManager()


async def wait_job(job, timeout=None):
    try:
        await asyncio.wait_for(asyncio.shield(job.task), timeout)
    except TimeoutError:
        pass
    except asyncio.CancelledError:
        # Propagate caller cancellation. A cancelled job has a terminal state.
        if not job.task.cancelled() or asyncio.current_task().cancelling():
            raise


async def get_check(store, actor, check_id, wait_seconds=20):
    job = manager.owned(store, actor, check_id)
    wait = max(0, min(MAX_POLL_WAIT_SECONDS, wait_seconds))
    if job.status == "running" and wait:
        await wait_job(job, wait)
    return job.state()


async def cancel_check(store, actor, check_id):
    return await manager.stop(manager.owned(store, actor, check_id))


async def shutdown_checks():
    await manager.shutdown()


def select_commands(root, command, lanes, all_lanes, prefixes):
    if command is not None:
        require(lanes is None and not all_lanes, "invalid", "Choose command or lanes")
        allowed_argv(root, command, prefixes)
        return None, {None: command}

    require((lanes is not None) != all_lanes, "invalid", "Choose lanes or all_lanes")
    config = load_project_config(root)
    commands = config.lanes
    names = list(commands) if all_lanes else lanes
    require(
        isinstance(names, list)
        and 1 <= len(names) <= 8
        and all(isinstance(name, str) and name in commands for name in names)
        and len(set(names)) == len(names),
        "invalid",
        "Select 1 to 8 distinct configured lanes",
    )
    for name in names:
        allowed_argv(root, commands[name], prefixes)
    return config.config_file, {name: commands[name] for name in names}


async def run_check(
    store,
    actor,
    command=None,
    workspace=None,
    task_id=None,
    timeout_seconds=30,
    lanes=None,
    all_lanes=False,
    background=False,
    sync_wait_seconds=SYNC_WAIT_SECONDS,
    *,
    subdir=None,
    workspace_slots=None,
):
    root = check_workspace(store, actor, workspace, task_id, subdir=subdir)
    prefixes = store.settings.check_commands
    config_file, commands = select_commands(root, command, lanes, all_lanes, prefixes)
    timeout = max(1, min(MAX_SECONDS, timeout_seconds))
    start = time.monotonic()
    deadline = asyncio.get_running_loop().time() + timeout

    async def run(job=None):
        slots = asyncio.Semaphore(4)
        active_pids = job.active_pids if job else set()
        outputs = {name: CommandOutput(active_pids) for name in commands}
        if job and command is not None:
            outputs[None] = CommandOutput(active_pids, job.stdout, job.stderr)
        results = {}

        async def run_one(name):
            output = outputs[name]
            async with slots:
                # A queued check may have lost access or an operand may have changed.
                current = check_workspace(
                    store, actor, workspace, task_id, subdir=subdir
                )
                require(current == root, "workspace_mismatch", "工作区目录已变更")
                argv = allowed_argv(root, commands[name], prefixes)
                if asyncio.get_running_loop().time() >= deadline:
                    return
                token = _command_output.set(output)
                try:
                    results[name] = await execute_check(root, argv, timeout)
                finally:
                    _command_output.reset(token)

        async def run_lane(name):
            try:
                await run_one(name)
            except Fault as exc:
                results[name] = {**outputs[name].result(), "stderr": exc.action}
            if job:
                job.completed_lanes += 1

        # One deadline covers workspace admission, queued lanes, spawn and execution.
        try:
            async with asyncio.timeout_at(deadline), workspace_slots or nullcontext():
                if command is not None:
                    await run_one(None)
                else:
                    async with asyncio.TaskGroup() as group:
                        for name in commands:
                            group.create_task(run_lane(name))
        except TimeoutError:
            pass
        for name, output in outputs.items():
            if name not in results:
                results[name] = output.result(timed_out=True)
        if command is not None:
            return results[None]
        lanes = []
        for name, lane_command in commands.items():
            result = results[name]
            ok = result["exit_code"] == 0 and not result["timed_out"]
            lanes.append({"lane": name, "command": lane_command, "ok": ok, **result})
        return {
            "workspace": str(root),
            "config_file": config_file,
            "ok": all(lane["ok"] for lane in lanes),
            "duration_ms": round((time.monotonic() - start) * 1000),
            "results": lanes,
        }

    if not background and timeout <= sync_wait_seconds:
        return await manager.run_foreground(run)
    job = CheckJob(
        actor,
        store.path,
        str(root),
        command,
        list(commands) if command is None else [],
        timeout,
    )
    manager.start(job, run)
    if background:
        return job.state()
    await wait_job(job, sync_wait_seconds)
    if "exit_code" in job.result or "results" in job.result:
        return job.result
    if job.status == "failed" and "code" in job.result:
        raise Fault(job.result["code"], job.result["stderr"])
    return job.state(DETACHED)


def _version_key(path):
    return tuple(int(part) for part in re.findall(r"\d+", path.name))


def _toolchain_path():
    entries = [p for p in os.get_exec_path() if os.path.isabs(p)]
    seen = set(entries)
    home = Path.home()
    candidates = [
        home / ".local/bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".cargo/bin",
        home / "go/bin",
        home / ".bun/bin",
        home / ".deno/bin",
        home / ".pyenv/shims",
        home / ".volta/bin",
        home / ".asdf/shims",
        home / ".fnm/current/bin",
    ]
    for nvm_root in (
        home / "devTools/nvm/versions/node",
        home / ".nvm/versions/node",
    ):
        if nvm_root.is_dir():
            versions = sorted(
                (p / "bin" for p in nvm_root.iterdir() if (p / "bin").is_dir()),
                key=lambda p: _version_key(p.parent),
                reverse=True,
            )
            if versions:
                candidates.append(versions[0])
    for directory in candidates:
        text = str(directory)
        if text not in seen and directory.is_dir():
            seen.add(text)
            entries.append(text)
    return os.pathsep.join(entries)


def tail_text(data):
    return data.decode(errors="replace")[-TAIL:]


@dataclass
class CommandOutput:
    active_pids: set[int]
    stdout: bytearray = field(default_factory=bytearray)
    stderr: bytearray = field(default_factory=bytearray)
    started_at: float = field(default_factory=time.monotonic)
    exit_code: int | None = None

    def result(self, timed_out=False):
        return {
            "exit_code": self.exit_code,
            "duration_ms": round((time.monotonic() - self.started_at) * 1000),
            "timed_out": timed_out,
            "stdout": tail_text(self.stdout),
            "stderr": tail_text(self.stderr),
        }


# Per-lane capture remains available to the coordinator after deadline cancellation.
_command_output = ContextVar("workspace_command_output", default=None)


@asynccontextmanager
async def check_process(argv, root, env, out_fd, err_fd, output):
    active_pids = output.active_pids

    async def launch():
        child = await asyncio.create_subprocess_exec(
            *argv,
            cwd=root,
            env=env,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=out_fd,
            stderr=err_fd,
        )
        active_pids.add(child.pid)
        return child

    spawn = asyncio.create_task(launch())

    async def reap():
        # Take ownership even when cancellation arrives during subprocess creation.
        child = await spawn
        if child.pid in active_pids:
            kill_group(child.pid)
            active_pids.remove(child.pid)
        output.exit_code = await child.wait()

    try:
        yield await asyncio.shield(spawn)
    finally:
        # A cancellation racing the deadline must not interrupt launch or reaping.
        cleanup = asyncio.create_task(reap())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await asyncio.shield(cleanup)
            raise


async def execute_check(root, argv, timeout_seconds):
    env = {
        k: os.environ[k]
        for k in ("HOME", "LANG", "TMPDIR", "LC_ALL", "DEVELOPER_DIR")
        if k in os.environ
    }
    env.update(
        PATH=_toolchain_path(),
        CI="1",
        npm_config_offline="true",
        npm_config_yes="false",
    )
    output = _command_output.get()
    limit = nullcontext()
    if output is None:
        output = CommandOutput(set())
        limit = asyncio.timeout(max(1, min(MAX_SECONDS, timeout_seconds)))
    output.started_at = time.monotonic()
    try:
        async with (
            limit,
            capture_pipe() as (out, out_fd),
            capture_pipe() as (err, err_fd),
            check_process(argv, root, env, out_fd, err_fd, output) as child,
        ):
            out_fd.close()
            err_fd.close()
            await asyncio.gather(
                child.wait(),
                read_tail(out, output.stdout),
                read_tail(err, output.stderr),
            )
    except TimeoutError:
        return output.result(timed_out=True)
    except OSError as exc:
        raise Fault("check_unavailable", "无法启动自检，请检查本机工具链") from exc
    return output.result()
