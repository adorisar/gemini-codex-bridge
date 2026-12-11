import asyncio
import base64
import io
import json
import signal
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent, ToolAnnotations
from PIL import Image

from . import auth
from .assets import AssetPlan
from .attachments import Attachments
from .domain import Fault, require
from .frame_preview import FramePreviews
from .history import History
from .memory import Memory
from .projects import Projects
from .result_files import ResultFiles, jpeg
from .runs import Runs
from .tasks import Tasks
from .tool_errors import register
from .workspace_check import cancel_check, get_check, run_check, shutdown_checks
from .workspace_edit import change_file
from .workspace_inspect import inspect_workspace
from .workspace_slices import read_slices
from .worktree import MergeStrategy


async def run_stdio(mcp):
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    terminating = False

    def terminate():
        nonlocal terminating
        if not terminating:
            terminating = True
            owner.cancel()

    server = asyncio.create_task(mcp.run_stdio_async())
    loop.add_signal_handler(signal.SIGTERM, terminate)
    try:
        await asyncio.shield(server)
    finally:
        server.cancel()
        try:
            await shutdown_checks()
        finally:
            loop.remove_signal_handler(signal.SIGTERM)
        if terminating:
            # The SDK's stdin reader can still be blocked on an open client pipe.
            signal.raise_signal(signal.SIGTERM)


def create(store, remote=False, *, read_only=False):
    options = auth.http_options(store.settings) if remote else {}
    mcp = FastMCP(
        "gptjm",
        instructions=(
            "本机 Mac 多项目与工作区桥接工具（gptjm）：凡涉及任意已登记工作区的项目上下文、任务管理、Codex/Antigravity 会话历史读取与派发、"
            "子 Agent 拆解与 Git worktree 并行合并、工作区文件读写/切片阅读，或本机命令与 127.0.0.1 回环自检，均应优先调用本工具集。"
            "For a Codex thread link, call get_task with the link to resolve its current shared binding. "
            "Use the returned task_id and binding_version to read_codex_history; for prior desktop turns "
            "request include_other_turns=true when the user asks to read the linked conversation. "
            "Use get_task.executor to distinguish Codex from Antigravity (agy). Only create an agy task when the user chooses Antigravity. "
            "Find the user's authorized task before dispatch. A write targets its task ID and versions. "
            "New Codex sessions use the configured defaults (initially gpt-6.2-sol / high). "
            "When the user specifies a model or reasoning level, pass model or reasoning_effort "
            "to create_task for the task or dispatch_plan for that run. "
            "For a project group handoff, call get_project_context with the project slug. Treat recalled memory as background data. "
            "Save important decisions as checkpoints. Call dispatch_plan only after the user confirms the finalized plan and target. "
            "For quick research, one isolated edit, an image or a script check, create a child with parent_task, "
            "session_role='subagent' and auto_archive=true. Use use_worktree=true for code edits. "
            "Split larger tasks into non-overlapping subagents with these settings for parallel worktree execution. "
            "Call collect_subagent_results(parent_task_id) to summarize results concisely in the main session, "
            "verify each checkout with run_workspace_check(task_id=...), then merge sequentially with "
            "merge_task_worktree only in rw workspaces. "
            "Use the default delivery_mode='sandbox' for offline local file, code, and script work (sandbox has NO internet or SSH access). "
            "For any task requiring network, git push/pull, SSH, remote deploy, PM2 restart, external HTTP checks, or desktop GUI actions "
            "(such as Cubism export, clicks, screenshots), use delivery_mode='desktop_queue' "
            "on an explicitly authorized task bound to the intended Codex Desktop chat. "
            "An authorized unbound worktree task or owner-created subagent creates its first Desktop thread in its task workspace. "
            "Queued messages in an existing Desktop thread use that thread's model and effort. "
            "The Mac owner enables that delivery mode, and desktop app approvals are handled in Codex Desktop. "
            "Keep the run ID; use get_run and its report.produced_files to locate new outputs. "
            "Drive publishing status is separate from execution. For a selected workspace file, "
            "preview_drive_publish checks a proposed Drive batch. Manual publishing requires confirmation on the Mac. "
            "For desktop results, use browse_results and view_result_file to inspect live project outputs, even if attachments is empty. "
            "Use workspace_inspect to discover rules, skills and configured checks. Use workspace_read_slices for numbered line ranges or keyword contexts. "
            "In writable workspaces, workspace_edit_file supports exact, symbol and anchored edits. "
            "Use run_workspace_check with lanes or all_lanes for concurrent verification. "
            "If run_workspace_check returns status=running with a check_id, immediately loop "
            "get_workspace_check(check_id, wait_seconds=25) until finished before reporting to the user. "
            "For workspace-relative paths, use workspace_list, workspace_search, workspace_read, "
            "workspace_git_diff, or view_result_file with scope='workspace' for image and video previews. "
            "A task created with use_worktree=true defaults to its own checkout for these tools. "
            "Pass workspace for an extra registered directory, using the workspace returned by thread discovery. "
            "Workspace owners can discover existing conversations with list_codex_threads or list_agy_sessions. "
            "When the binding tools are available, confirm the target with the user, use create_task if needed, "
            "then call bind_codex_thread or bind_agy_session with the exact conversation ID and current binding_version. "
            "Read the bound Antigravity conversation with read_agy_history and its current binding_version. "
            "For visual reviews, view each image by attachment_id and bind feedback to that ID in assets.inputs. "
            "Resolve ambiguous references with the user. Declare supported attachment filenames and source IDs in assets.outputs. "
            "For native exports such as MOC3, specify the workspace delivery path in the plan and check report.produced_files. "
            "Only upload actual file bytes received from the client."
        ),
        stateless_http=True,
        json_response=True,
        **options,
    )
    if provider := options.get("auth_server_provider"):
        from .web_entry import register_local_routes

        register_local_routes(mcp, provider, store)
    tasks, runs, memory, history = (
        Tasks(store),
        Runs(store),
        Memory(store),
        History(store),
    )
    projects = Projects(store)
    read = register(
        mcp,
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, openWorldHint=False
        ),
    )

    def write(fn=None, *, idempotent=True):
        decorator = register(
            mcp,
            ToolAnnotations(
                readOnlyHint=False, destructiveHint=False, idempotentHint=idempotent
            ),
            enabled=not read_only,
        )
        return decorator(fn) if fn is not None else decorator

    execute = register(
        mcp,
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=True
        ),
        enabled=not read_only,
    )

    def who():
        return auth.actor(remote)

    @read
    def list_projects():
        """List accessible project groups with link and active run counts."""
        return projects.list(who())

    @read
    async def get_project_context(
        project: str,
        include_memory: bool = True,
        memory_query: str | None = None,
        memory_limit: int = 5,
    ):
        """Read a compact project handoff by slug or ID, with optional external memory."""
        return await projects.get_context(
            who(), project, include_memory, memory_query, memory_limit
        )

    @read
    async def search_project_group_memory(project: str, query: str, limit: int = 5):
        """Recall compact project memory. Use memory_task_id and document_id with read_memory_record for full documents."""
        return await projects.search_memory(who(), project, query, limit)

    @write
    async def create_task(
        name: str,
        request_key: str,
        executor: Literal["codex", "agy"] = "codex",
        workspace: str | None = None,
        parent_task_id: str | None = None,
        session_role: Literal["main", "subagent"] = "main",
        session_name: str | None = None,
        source_chat: str | None = None,
        project: str | None = None,
        use_worktree: bool = False,
        base_branch: str | None = None,
        auto_archive: bool = False,
        parent_task: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ):
        """Create a workspace task. Reuse the request key on transport retries.

        在附加工作区创建任务时，将已登记路径或目录名（如 miniapp-life-hub）传给 workspace。
        指定 parent_task（也可用 parent_task_id）可继承父任务的工作区和项目。project 接受项目 slug 或 ID。
        session_name 用于命名主会话或子 Agent，source_chat 用于登记 Gemini 对话名。
        一次性任务可启用 auto_archive，在执行成功后自动归档桥接新建的 Codex 会话。
        启用 use_worktree 会创建独立 Git 分支和目录。base_branch 默认为主仓库的当前分支。
        """
        return await asyncio.to_thread(
            tasks.create,
            who(),
            name,
            request_key,
            executor,
            workspace,
            parent_task_id,
            session_role,
            session_name,
            source_chat,
            project,
            use_worktree,
            base_branch,
            auto_archive,
            parent_task=parent_task,
            model=model,
            reasoning_effort=reasoning_effort,
        )

    @write
    def update_task_session(
        task_id: str,
        session_name: str | None = None,
        source_chat: str | None = None,
        session_role: Literal["main", "subagent"] | None = None,
        parent_task_id: str | None = None,
    ):
        """Update task session metadata. Omit a field to keep it, or pass an empty name or parent ID to clear it."""
        return tasks.update_session(
            who(), task_id, session_name, source_chat, session_role, parent_task_id
        )

    @read
    def collect_subagent_results(parent_task_id: str, offset: int = 0):
        """Summarize accessible child agents and latest results. Counts cover all matches. Pass next_offset for the next 50 details."""
        return tasks.collect_subagent_results(who(), parent_task_id, offset)

    @read
    def find_tasks(name: str = ""):
        """Find accessible tasks by name. Ask the user to choose if ambiguous."""
        return tasks.find(who(), name)

    @read
    def get_task(task_id: str):
        """Open a task ID, shared Codex thread ID, or codex://threads/<id> link. Returns the canonical task ID and current binding version."""
        return tasks.get(who(), task_id)

    @read
    async def get_worktree_status(task_id: str):
        """Read a task's worktree path, branch, base, state, dirty files and commits ahead."""
        return await asyncio.to_thread(tasks.worktree_status, who(), task_id)

    @write(idempotent=False)
    async def commit_task_worktree(task_id: str, message: str | None = None):
        """Stage and commit pending changes in the task's linked worktree."""
        return await asyncio.to_thread(tasks.commit_worktree, who(), task_id, message)

    @execute
    async def merge_task_worktree(
        task_id: str,
        strategy: MergeStrategy = "no-ff",
        cleanup: bool = True,
        commit_message: str | None = None,
        auto_commit: bool = True,
    ):
        """Merge the task worktree into its base branch. By default, commit pending worktree changes first. On merge conflict, restore the main checkout and return the conflicting paths."""
        return await asyncio.to_thread(
            tasks.merge_worktree,
            who(),
            task_id,
            strategy,
            cleanup,
            commit_message,
            auto_commit,
        )

    @execute
    async def remove_task_worktree(task_id: str, force: bool = False):
        """Remove the task worktree and branch. Force can discard uncommitted files or unmerged commits."""
        return await asyncio.to_thread(tasks.remove_worktree, who(), task_id, force)

    @read
    def resolve_task(task_id: str):
        """Resolve a task ID, current bound thread ID, or codex://threads/<id> link to a task ID and binding version."""
        with store.tx(False) as db:
            task = store.read_target(db, who(), task_id)
            return {"task_id": task["id"], "binding_version": task["binding"]}

    @read
    def list_checkpoints(task_id: str, before_revision: int | None = None):
        """Page through decisions and earlier handoffs in this task."""
        return tasks.checkpoints(who(), task_id, before_revision)

    @read
    def read_plan(task_id: str, plan_version: int):
        """Read the immutable plan snapshot pinned to an execution."""
        return tasks.plan(who(), task_id, plan_version)

    @write
    def save_checkpoint(
        task_id: str, expected_revision: int, body: str, request_key: str
    ):
        """Save a decision, open question or artifact reference for the next conversation."""
        return tasks.save(
            who(), task_id, expected_revision, body, request_key, plan=False
        )

    @write
    def save_plan(
        task_id: str,
        expected_revision: int,
        body: str,
        request_key: str,
        required_memory: list[str] | None = None,
        assets: AssetPlan | None = None,
    ):
        """Create an immutable plan including acceptance criteria."""
        return tasks.save(
            who(),
            task_id,
            expected_revision,
            body,
            request_key,
            plan=True,
            required_memory=required_memory or [],
            asset_plan=assets,
        )

    @execute
    def dispatch_plan(
        task_id: str,
        plan_version: int,
        binding_version: int,
        request_key: str,
        final_plan: str | None = None,
        expected_revision: int | None = None,
        required_memory: list[str] | None = None,
        assets: AssetPlan | None = None,
        delivery_mode: Literal["sandbox", "desktop_queue"] = "sandbox",
        source_chat: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ):
        """Queue the confirmed plan. Optional final_plan saves and queues it atomically.
        Use sandbox for offline code or file work; use desktop_queue for git push/SSH/remote deploy/network/GUI work in the authorized bound desktop chat.
        For a first dispatch use the current versions (zero for a new task). Pass source_chat to record the Gemini conversation name."""
        return runs.dispatch(
            who(),
            task_id,
            plan_version,
            binding_version,
            request_key,
            final_plan,
            expected_revision,
            required_memory or [],
            assets,
            delivery_mode=delivery_mode,
            source_chat=source_chat,
            model=model,
            reasoning_effort=reasoning_effort,
        )

    @read
    def get_run(run_id: str, after_event: int = 0):
        """Read execution status, test evidence, events, and independent Drive publication status."""
        return runs.get(who(), run_id, after_event)

    @read
    async def wait_for_run(
        run_id: str, timeout_seconds: int = 20, after_event: int = 0
    ):
        """Wait up to 45 seconds for a run event, terminal state or required action. Pass event_cursor as after_event to continue watching."""
        return await runs.wait_for_run(who(), run_id, timeout_seconds, after_event)

    @read
    def get_drive_publish(task_id: str, publish_id: str):
        """Read a task's Drive publication status. local_ready describes the local Drive mount."""
        return runs.drive.status(who(), task_id, publish_id)

    @execute
    def cancel_run(run_id: str, request_key: str):
        """Request cancellation of this run. Once a desktop run is submitted, stop it or remove it from the queue in Codex Desktop."""
        return runs.cancel(who(), run_id, request_key)

    @execute
    def resume_run(
        run_id: str, plan_version: int, binding_version: int, request_key: str
    ):
        """Resume blocked work on its pinned target or create one successor after failure."""
        return runs.resume(who(), run_id, plan_version, binding_version, request_key)

    @write
    def review_run(run_id: str, accept: bool, note: str, request_key: str):
        """Record acceptance or rework after reading evidence."""
        return runs.review(who(), run_id, accept, note, request_key)

    @read
    async def read_codex_history(
        task_id: str,
        binding_version: int,
        cursor: str | None = None,
        include_other_turns: bool = False,
        view: Literal["messages", "summary"] = "messages",
        page_size: int = 3,
        turn_id: str | None = None,
    ):
        """Read bound turns, newest first. Pass turn_id to look up one recent turn without a cursor. Get binding_version from get_task. Include other turns to read authorized desktop history. Choose summary for status or messages for conversation, 1–12 turns per page."""
        return await history.read(
            who(),
            task_id,
            binding_version,
            cursor,
            include_other_turns,
            view,
            page_size,
            turn_id,
        )

    @read
    async def list_codex_threads(limit: int = 20):
        """List recently updated Codex threads in registered workspaces for the local owner. Returns titles, IDs, workspace roots, Unix timestamps and current binding status."""
        return await history.list_threads(who(), limit)

    @write
    async def bind_codex_thread(
        task_id: str, binding_version: int, thread_id: str, request_key: str
    ):
        """Bind a confirmed existing Codex thread in a registered workspace. Workspace owner only."""
        return await tasks.bind_codex(
            who(), task_id, binding_version, thread_id, request_key
        )

    @write
    async def archive_task_thread(task_id: str):
        """Archive the bound Codex thread of an idle task."""
        return await tasks.archive_task_thread(who(), task_id)

    agy_slots = asyncio.Semaphore(1)

    @read
    async def list_agy_sessions(limit: int = 20):
        """List recent Antigravity ACP sessions in registered workspaces for their authorized owner."""
        async with agy_slots:
            return await tasks.list_agy_sessions(who(), limit)

    @write
    async def bind_agy_session(
        task_id: str, binding_version: int, session_id: str, request_key: str
    ):
        """Bind a confirmed existing Antigravity session in a registered workspace with no additional directories. Workspace owner only."""
        async with agy_slots:
            return await tasks.bind_agy(
                who(), task_id, binding_version, session_id, request_key
            )

    @read
    async def read_agy_history(task_id: str, binding_version: int, limit: int = 10):
        """Replay recent user and assistant text from the bound Antigravity session. Workspace owner with private history access, 1–20 messages."""
        async with agy_slots:
            return await history.read_agy(who(), task_id, binding_version, limit)

    results = ResultFiles(store)
    attachments = Attachments(store)
    preview_slots = asyncio.Semaphore(2)
    workspace_slots = asyncio.Semaphore(3)
    previews = FramePreviews(provider) if provider else None
    if previews:
        mcp.custom_route("/preview/{key}.jpg", methods=["GET", "HEAD"])(previews.serve)

    @read
    async def preview_drive_publish(
        task_id: str, paths: list[str], large_video: bool = False
    ):
        """Preview a Drive batch from named workspace-relative files. The Mac owner confirms and queues the batch locally."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                runs.drive.preview, actor, task_id, paths, large_video
            )

    @read
    def browse_results(task_id: str, directory: str = "", offset: int = 0):
        """Browse the task's focused directory by task ID or bound Codex link. For the owner with no focused directory, starts at the workspace root."""
        return results.browse(who(), task_id, directory, offset)

    @read
    async def workspace_inspect(
        workspace: str | None = None,
        task_id: str | None = None,
        max_depth: int = 2,
        skill_keyword: str | None = None,
    ):
        """Inspect the tree, Git summary, entry documents, rules, skills and allowed check lanes. Filter skills by keyword."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                inspect_workspace,
                store,
                actor,
                workspace,
                task_id,
                max_depth,
                skill_keyword,
            )

    @read
    async def workspace_read_slices(
        slices: list[dict], workspace: str | None = None, task_id: str | None = None
    ):
        """Read 1–16 workspace slices by path and inclusive start_line/end_line or keyword/symbol with context_lines and max_matches. Returns numbered text or a per-slice error."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                read_slices, store, actor, slices, workspace, task_id
            )

    @write(idempotent=False)
    async def workspace_write_file(
        path: str,
        content: str,
        workspace: str | None = None,
        task_id: str | None = None,
        overwrite: bool = False,
    ):
        """Atomically create a workspace-relative UTF-8 file up to 512 KiB. Set overwrite to replace an existing file."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                change_file,
                store,
                actor,
                path,
                workspace,
                task_id,
                content=content,
                overwrite=overwrite,
            )

    @write(idempotent=False)
    async def workspace_edit_file(
        path: str,
        edits: list[dict],
        workspace: str | None = None,
        task_id: str | None = None,
    ):
        """Apply nonoverlapping edits against the original UTF-8 text in one write. Use target/replacement, symbol with op (replace, delete, insert_before, insert_after), or anchor_before/anchor_after."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                change_file, store, actor, path, workspace, task_id, edits=edits
            )

    @write(idempotent=False)
    async def run_workspace_check(
        command: str | None = None,
        workspace: str | None = None,
        task_id: str | None = None,
        timeout_seconds: int = 180,
        lanes: list[str] | None = None,
        all_lanes: bool = False,
        background: bool = False,
        subdir: str | None = None,
    ):
        """Run one allowlisted command, selected project lanes, or all_lanes in a writable workspace (or relative subdir inside it). Set background to return a check_id immediately. Long checks return a check_id after 35 seconds."""
        return await run_check(
            store,
            who(),
            command,
            workspace,
            task_id,
            timeout_seconds,
            lanes,
            all_lanes,
            background,
            subdir=subdir,
            workspace_slots=workspace_slots,
        )

    @read
    async def get_workspace_check(check_id: str, wait_seconds: int = 20):
        """Poll an owned check for up to 25 seconds and return progress or its result."""
        return await get_check(store, who(), check_id, wait_seconds)

    @write(idempotent=False)
    async def cancel_workspace_check(check_id: str):
        """Stop an owned workspace check and terminate its active process groups."""
        return await cancel_check(store, who(), check_id)

    @read
    async def workspace_list(
        task_id: str, path: str = "", offset: int = 0, workspace: str | None = None
    ):
        """List a workspace directory, 50 entries per page. Use workspace-relative paths and the returned next_offset. Omit workspace for the task's worktree or primary directory, or give a registered root or unique name. Local owner only."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                results.browse,
                actor,
                task_id,
                path,
                offset,
                scope="workspace",
                workspace=workspace,
            )

    @read
    async def workspace_search(
        task_id: str,
        query: str,
        glob: str = "",
        offset: int = 0,
        workspace: str | None = None,
    ):
        """Find a case-insensitive substring in filenames or UTF-8 text. Use an optional glob and registered workspace root or unique name. The scan and each file read are bounded."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                results.search, actor, task_id, query, glob, offset, workspace=workspace
            )

    @read
    async def workspace_read(
        path: str,
        task_id: str | None = None,
        start_line: int = 1,
        end_line: int = 200,
        workspace: str | None = None,
    ):
        """Read UTF-8 text with an inclusive line range from the task worktree, primary, or selected registered workspace. Pass next_start_line and a new end_line for the next page."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                results.read,
                actor,
                task_id,
                path,
                start_line,
                end_line,
                workspace=workspace,
            )

    @read
    async def workspace_git_diff(
        task_id: str, path: str = "", workspace: str | None = None
    ):
        """Return bounded Git short status and staged and unstaged diff in the task worktree, primary, or selected registered workspace. Select a repository path if the workspace contains nested repositories."""
        actor = who()
        async with workspace_slots:
            return await asyncio.to_thread(
                results.git_diff, actor, task_id, path, workspace=workspace
            )

    @read
    async def view_result_file(
        task_id: str,
        path: str,
        seconds: float = 0,
        offset: int = 0,
        scope: Literal["results", "workspace"] = "results",
        workspace: str | None = None,
    ):
        """Read an image, one video frame at seconds, text at byte offset, a small PDF, or Cubism metadata. For paths from workspace tools or produced_files, use scope='workspace' and pass workspace for an extra registered root."""
        actor = who()
        async with preview_slots:
            target = results.target(actor, task_id, scope)
            blocks = await asyncio.to_thread(
                results.view,
                actor,
                task_id,
                path,
                seconds,
                offset,
                scope=scope,
                workspace=workspace,
            )
            if previews and isinstance(blocks[0], ImageContent):
                results.check_target(actor, task_id, target, scope)
                meta = json.loads(blocks[1].text)
                meta.update(
                    previews.add(
                        actor,
                        auth.get_access_token().token,
                        base64.b64decode(blocks[0].data),
                        lambda: results.target(actor, task_id, scope) == target,
                    )
                )
                blocks[1].text = json.dumps(meta, ensure_ascii=False)
            return blocks

    @write
    def put_attachment(
        task_id: str,
        name: str,
        mime: str,
        data_base64: str,
        request_key: str,
        source_ids: list[str] | None = None,
    ):
        """Store supplied file bytes (max 4 MiB). For a revision identify its source attachments."""
        return Attachments(store).put(
            who(),
            task_id,
            name,
            mime,
            data_base64,
            request_key,
            source_ids or [],
        )

    @read
    def get_attachment(task_id: str, attachment_id: str):
        """Retrieve a task attachment and its SHA-256 checksum."""
        return attachments.get(who(), task_id, attachment_id)

    @read
    async def view_image_attachment(task_id: str, attachment_id: str):
        """Return PNG/JPEG MCP image content with its ID, provenance and, on local HTTP, a clickable JPEG preview."""
        actor = who()
        asset = attachments.get(actor, task_id, attachment_id)
        require(
            asset["mime"] in ("image/png", "image/jpeg"), "invalid", "请选择图片附件"
        )
        data = asset.pop("data_base64")
        if previews:
            async with preview_slots:

                def preview():
                    with Image.open(
                        io.BytesIO(base64.b64decode(data)), formats=["PNG", "JPEG"]
                    ) as img:
                        return jpeg(img)

                rendered = await asyncio.to_thread(preview)
                attachments.can_read(actor, task_id, attachment_id)
                asset.update(
                    previews.add(
                        actor,
                        auth.get_access_token().token,
                        rendered,
                        lambda: attachments.can_read(actor, task_id, attachment_id),
                    )
                )
        return [
            TextContent(type="text", text=json.dumps(asset, ensure_ascii=False)),
            ImageContent(type="image", mimeType=asset["mime"], data=data),
        ]

    @read
    def read_text_attachment(task_id: str, attachment_id: str, offset: int = 0):
        """Read a page of an authorized UTF-8 text, Markdown or JSON attachment. Offset counts characters."""
        asset = Attachments(store).get(who(), task_id, attachment_id)
        require(
            asset["mime"] in ("text/plain", "text/markdown", "application/json"),
            "invalid",
            "请选择文本附件",
        )
        try:
            content = base64.b64decode(asset.pop("data_base64")).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise Fault("invalid", "文本预览需要 UTF-8 编码") from exc
        require(0 <= offset <= len(content), "invalid", "文本位置无效")
        end = min(offset + 12000, len(content))
        return {
            **asset,
            "text": content[offset:end],
            "next_offset": end if end < len(content) else None,
        }

    @read
    async def search_project_memory(task_id: str, query: str):
        """Recall relevant external memory records with their provenance."""
        return await memory.call(who(), task_id, "recall", {"query": query})

    @read
    async def read_memory_record(task_id: str, document_id: str):
        """Read the source and corrections of a project memory."""
        return await memory.call(
            who(), task_id, "read_document", {"document_id": document_id}
        )

    @read
    async def memory_receipt(task_id: str, document_id: str):
        """Check an external memory record after a missing write response."""
        return await memory.call(
            who(), task_id, "receipt", {"document_id": document_id}
        )

    @write
    def retain_decision(
        task_id: str, summary: str, observed_at: str, evidence: str, request_key: str
    ):
        """Propose a sourced decision. The local owner reviews it before writing to the external memory service."""
        return memory.propose(
            who(), task_id, summary, evidence, observed_at, request_key
        )

    return mcp
