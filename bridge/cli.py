import argparse
import asyncio
import base64
import json
import os
from pathlib import Path

from . import admin
from .attachments import MAX_BYTES, TYPES, Attachments
from .auth import principal
from .config import Settings
from .domain import OWNER, Fault, require
from .drive_mirror import DriveMirror
from .drive_publisher import DrivePublisher
from .interactions import Interactions
from .memory import Memory
from .server import create, run_stdio
from .store import Store
from .supervisor import serve
from .tasks import Tasks
from .worker import serve_worker


def init(path, workspace, state):
    workspace = Path(workspace).expanduser().resolve(strict=True)
    state = Path(state).expanduser().resolve()
    require(
        workspace.is_dir() and not state.is_relative_to(workspace),
        "invalid",
        "运行数据目录须在工作区外",
    )
    lines = [
        "workspace = " + json.dumps(str(workspace)),
        "state = " + json.dumps(str(state)),
    ]
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("x") as out:
        out.write("\n".join(lines) + "\n")
    print(path)


def add_drive_commands(sub):
    policy = sub.add_parser(
        "drive-policy", help="Set a task's local Drive publication policy"
    )
    policy.add_argument("task")
    policy.add_argument("mode", choices=("off", "manual", "auto"))
    policy.add_argument("--root", action="append", default=[])
    policy.add_argument("--alias")
    publish = sub.add_parser(
        "drive-publish", help="Preview or explicitly queue selected workspace files"
    )
    publish.add_argument("task")
    publish.add_argument("--path", action="append", required=True)
    publish.add_argument("--large-video", action="store_true")
    publish.add_argument("--confirm")
    publish.add_argument("--request-key")
    status = sub.add_parser("drive-status", help="Read a Drive publication")
    status.add_argument("task")
    status.add_argument("publish_id")
    sub.add_parser(
        "drive-retry", help="Requeue a pinned Drive publication"
    ).add_argument("publish_id")
    pin = sub.add_parser("drive-pin", help="Retain an archived Drive publication")
    pin.add_argument("publish_id")
    pin.add_argument("--unpin", action="store_true")
    prune = sub.add_parser(
        "drive-prune", help="Preview or confirm cleanup of managed Drive files"
    )
    prune.add_argument("task")
    prune.add_argument("--apply", metavar="CONFIRMATION")
    sub.add_parser(
        "drive-publisher", help="Run the independent Drive worker"
    ).add_argument("--once", action="store_true")


def drive_command(store, args):
    drive = DriveMirror(store)
    match args.command:
        case "drive-policy":
            return drive.set_policy(OWNER, args.task, args.mode, args.root, args.alias)
        case "drive-publish":
            return drive.manual(
                OWNER,
                args.task,
                args.path,
                large_video=args.large_video,
                confirm=args.confirm,
                request_key=args.request_key,
            )
        case "drive-status":
            return drive.status(OWNER, args.task, args.publish_id)
        case "drive-retry":
            return drive.retry(OWNER, args.publish_id)
        case "drive-pin":
            return drive.pin(OWNER, args.publish_id, not args.unpin)
        case "drive-prune":
            if args.apply is None:
                return drive.prune_preview(OWNER, args.task)
            return DrivePublisher(store).prune(OWNER, args.task, args.apply)
        case "drive-publisher":
            return DrivePublisher(store).run(args.config.resolve(), once=args.once)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="gemini-codex-bridge")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".config/gemini-codex-bridge/config.toml",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    init_p = sub.add_parser("init")
    init_p.add_argument("--workspace", required=True)
    init_p.add_argument(
        "--state",
        default=str(Path.home() / "Library/Application Support/GeminiCodexBridge"),
    )
    up = sub.add_parser("up", help="Run supervised local services in the foreground")
    up.add_argument(
        "--http",
        action="store_true",
        help="Enable the loopback panel and configured OAuth MCP",
    )
    sub.add_parser("stdio").add_argument("--read-only", action="store_true")
    for name in ("http", "worker", "backend"):
        sub.add_parser(name)
    sub.add_parser(
        "approve-link", help="Approve a specific Gemini pairing code locally"
    ).add_argument("reference")
    sub.add_parser(
        "events-token", help="Rotate the read-only Chrome notification key"
    ).add_argument("--revoke", action="store_true")
    ident = sub.add_parser("principal")
    ident.add_argument("issuer")
    ident.add_argument("subject")
    grant = sub.add_parser(
        "grant",
        help="Replace an actor's task grants. Desktop queue requires an explicit grant.",
    )
    grant.add_argument("task")
    grant.add_argument("principal")
    grant.add_argument(
        "permissions",
        nargs="*",
        help="Use desktop_queue to opt in for this task, including local:owner.",
    )
    attachment = sub.add_parser(
        "add-attachment", help="Share this selected local file with a task"
    )
    attachment.add_argument("task")
    attachment.add_argument("file", type=Path)
    attachment.add_argument("--source", action="append", default=[])
    attachment.add_argument("--request-key", required=True)
    retain = sub.add_parser(
        "retain-decision",
        help="Store a locally reviewed decision in the external memory service",
    )
    retain.add_argument("task")
    retain.add_argument("file", type=Path)
    sub.add_parser("questions")
    answer = sub.add_parser("answer")
    answer.add_argument("question")
    answer.add_argument("json_file", type=Path)
    bind_agy = sub.add_parser(
        "bind-agy-session",
        help="Locally bind an existing Antigravity session as private",
    )
    bind_agy.add_argument("task")
    bind_agy.add_argument("binding_version", type=int)
    bind_agy.add_argument("session_id")
    bind_agy.add_argument("--request-key", required=True)
    for name in ("show-decision", "approve-decision"):
        sub.add_parser(name).add_argument("decision")
    backup = sub.add_parser("backup")
    backup.add_argument("destination", type=Path)
    resolve = sub.add_parser("resolve-stopped")
    resolve.add_argument("run")
    resolve.add_argument("--evidence", required=True)
    add_drive_commands(sub)
    args = parser.parse_args()
    if args.command == "init":
        return init(args.config, args.workspace, args.state)
    if args.command == "principal":
        return print(principal(args.issuer, args.subject))
    settings = Settings.load(args.config)
    store = Store(settings)
    if args.command.startswith("drive-"):
        try:
            result = drive_command(store, args)
        except Fault as exc:
            parser.exit(2, f"{exc.code}: {exc.action}\n")
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if args.command == "approve-link":
        from .local_oauth import LocalIssuer

        require(settings.oauth.get("mode") == "local", "config", "需要本机 OAuth 模式")
        LocalIssuer(settings).approve(args.reference)
        return print("已批准本次连接，请回到配对页继续。")
    if args.command == "events-token":
        from .web_entry import RunEvents

        token = RunEvents(store).rotate(args.revoke)
        return print(token or "已撤销 Chrome 状态订阅密钥。")
    if args.command == "http":
        from .web_entry import run_http

        return run_http(create(store, True) if settings.oauth else None, store)
    if args.command == "up":
        return asyncio.run(serve(args.config.resolve(), settings, http=args.http))
    if args.command == "stdio":
        return asyncio.run(run_stdio(create(store, read_only=args.read_only)))
    if args.command == "backend":
        return admin.backend(settings)
    if args.command == "worker":
        return asyncio.run(serve_worker(store))
    if args.command == "grant":
        return Tasks(store).grant(args.task, args.principal, args.permissions)
    if args.command == "add-attachment":
        require(args.file.is_file(), "invalid", "请选择常规文件")
        with args.file.open("rb") as f:
            data = f.read(MAX_BYTES + 1)
        require(len(data) <= MAX_BYTES, "invalid", "附件超过 4 MiB")
        result = Attachments(store).put(
            OWNER,
            args.task,
            args.file.name,
            TYPES.get(args.file.suffix.lower()),
            base64.b64encode(data).decode(),
            args.request_key,
            args.source,
        )
        return print(json.dumps(result, ensure_ascii=False))
    if args.command == "questions":
        return print(json.dumps(Interactions(store).list(), ensure_ascii=False))
    if args.command == "answer":
        return Interactions(store).answer(
            args.question, json.loads(args.json_file.read_text())
        )
    if args.command == "bind-agy-session":
        try:
            result = asyncio.run(
                Tasks(store).bind_agy(
                    OWNER,
                    args.task,
                    args.binding_version,
                    args.session_id,
                    args.request_key,
                )
            )
        except Fault as exc:
            parser.exit(2, f"{exc.code}: {exc.action}\n")
        return print(json.dumps(result))
    if args.command == "show-decision":
        return print(
            json.dumps(Memory(store).candidate(args.decision), ensure_ascii=False)
        )
    if args.command == "approve-decision":
        return print(
            json.dumps(
                asyncio.run(Memory(store).approve(args.decision)), ensure_ascii=False
            )
        )
    if args.command == "backup":
        return admin.backup(store, args.destination)
    if args.command == "resolve-stopped":
        return admin.resolve_stopped(store, args.run, args.evidence)
    if args.command == "retain-decision":
        record = json.loads(args.file.read_text())
        result = asyncio.run(Memory(store).retain(OWNER, args.task, **record))
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
