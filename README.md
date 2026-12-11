<div align="center">
  <img src="docs/assets/logo.png" alt="Gemini Codex Bridge project artwork" width="360">
  <h1>Gemini Codex Bridge</h1>
  <p><strong>Cyber Foreman — Oh, Gemini! (赛博包工头-噢，基米)</strong></p>
  <p><a href="README.md">English</a> | <a href="README_CN.md">简体中文</a></p>
  <p>
    <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+"></a>
    <a href="LICENSE"><img src="https://img.shields.io/github/license/adorisar/gemini-codex-bridge" alt="MIT License"></a>
    <a href="https://github.com/adorisar/gemini-codex-bridge/actions/workflows/ci.yml"><img src="https://github.com/adorisar/gemini-codex-bridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
    <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-stdio%20%7C%20Streamable%20HTTP-2C6949" alt="MCP stdio and Streamable HTTP"></a>
  </p>
</div>

**A macOS-first MCP bridge that lets Gemini plan, inspect, and review while Codex or Antigravity executes on your Mac.**

When you split work across AI tools—discussing architecture in Gemini, running code changes in Codex, and checking diffs locally—context gets lost the moment a tab closes or a chat hits its limit. Gemini Codex Bridge keeps the whole lifecycle in a local SQLite database with stable task IDs, versioned plans, and idempotent dispatch, so you can kick off a run in one client and inspect or review it in another.

```mermaid
flowchart LR
    Gemini["Gemini (Web / Desktop)"] <-->|"OAuth + Streamable HTTP"| Bridge
    Local["Codex / Antigravity / Local MCP"] <-->|"stdio"| Bridge
    Panel["Local Web Panel (:8376/ui)"] <--> Bridge

    Bridge["Bridge & Worker (macOS)"] <--> State[("Local SQLite")]
    State -->|"read-only snapshot"| Menu["macOS Menu Bar & Notifications"]

    Bridge -->|"inspect / edit / allowlisted checks"| Work["Registered Workspaces & Git Worktrees"]
    Bridge -->|"app-server (isolated)"| Sandbox["Codex Sandbox"]
    Bridge -->|"codex queue (authorized)"| Desktop["Codex Desktop"]
    Bridge -->|"acp --sandbox"| ACP["Antigravity"]
    Sandbox <--> Work
    Desktop <--> Work
    ACP <--> Work

    Bridge -.->|"optional stdio"| Memory["External Memory MCP (e.g. Hikari)"]
    Local -.->|"peer mount"| Memory
    Bridge -.->|"approved originals / notes"| Drive["Google Drive (Desktop Mount)"]
    Drive -.->|"read large files & shared memory"| Gemini
```

## What it does

- **Three execution backends, one queue:** Run offline code edits in **Codex Sandbox** (`codex app-server`), hand authorized GUI/network/deploy tasks to **Codex Desktop Queue** (`codex queue`), or dispatch to **Antigravity** (`agy acp --sandbox`)—all sharing one concurrency pool and per-session lock.
- **Parallel subagents in Git worktrees:** Spin up child tasks with `use_worktree=true` so multiple Codex workers edit non-overlapping parts of a repo concurrently, then collect results, run checks, and merge cleanly.
- **Multi-workspace inspection & allowlisted checks:** Register multiple repos and let the calling model inspect directory trees, read line/symbol slices, diff Git status, edit files, and run allowlisted test/lint commands directly.
- **Crash-safe reconciliation & lock handoff:** If a connection drops or a response is lost, the worker reconciles from local Codex rollout logs and unsubscribes idle threads (`thread/unsubscribe`) so Codex Desktop can immediately resume without lock fights.
- **Rich media, attachments & Google Drive:** Pass up to 4 MiB per attachment with per-image instructions and SHA-256 provenance, preview video frames (FFmpeg) and frame text (macOS Swift OCR), or publish large files (>4 MiB, videos, original art) to a **Google Drive desktop mount** for cross-client reading.
- **macOS native UX:** Includes a loopback project/handoff web panel (`/ui`), a lightweight native menu bar monitor reading SQLite snapshots, native UserNotifications with click-to-copy review prompts, and consistent SQLite backups.
- **Pluggable memory (zero lock-in):** Runs completely standalone by default. When you want shared long-term memory across Gemini, Codex, Antigravity, Claude, or Cursor, you can either store Markdown notes in **Google Drive** (zero extra server) or plug in an external MCP memory server such as **Hikari**, Basic Memory, or Graphiti.

> **Note on the Chrome extension (`chrome-frames/`):** This browser extension has seen very little real-world use and is currently **very incomplete**. Treat it as a rough experiment for Gemini Web; if you use another web client, you will need to adapt the selectors and manifest yourself. See [Chrome extension & adaptation](docs/chrome-extension.md).

## Quickstart (2 minutes)

Requires **macOS**, Python 3.12+, `uv`, Git, and a signed-in `codex` CLI. Clone the repo into a stable directory and point `init` at an **existing** workspace:

```sh
uv sync --locked
uv run --locked gemini-codex-bridge init --workspace "$HOME/Projects/example-project"
uv run --locked gemini-codex-bridge up --http
```

Open `http://127.0.0.1:8376/ui` while `up --http` is running. `init` writes a minimal config to `~/.config/gemini-codex-bridge/config.toml` (and refuses to overwrite an existing file). Pass `--config PATH` before any subcommand to run a separate instance. See [config.example.toml](config.example.toml) for all options and [macOS app guide](docs/macos-app.md) for the menu bar and custom local builds.

## Connect your clients

### Gemini Web

Add an `[oauth]` block to your bridge config, restart with `up --http`, and proxy your HTTPS domain to `127.0.0.1:8376`:

```toml
[oauth]
mode = "local"
issuer = "https://bridge.example.com"
resource = "https://bridge.example.com/mcp"
```

Create a custom MCP app in Gemini with the `resource` URL (leave client ID/secret empty for local pairing), approve the one-time code on your Mac with `uv run --locked gemini-codex-bridge approve-link CODE`, and return to the pairing page. Full routing and external OAuth instructions are in [Remote OAuth](docs/oauth-remote.md).

### Codex

Add this to `~/.codex/config.toml` (using the absolute path to your checkout's venv binary):

```toml
[mcp_servers.gemini_codex_bridge]
command = "/Users/you/Projects/gemini-codex-bridge/.venv/bin/gemini-codex-bridge"
args = ["stdio"]
```

### Antigravity

Merge into `mcpServers` in `~/.gemini/config/mcp_config.json` and reload MCP (the example below is read-only; to let the bridge dispatch *to* Antigravity, set `agy = ["agy", "acp", "--sandbox"]` in the bridge config):

```json
{
  "mcpServers": {
    "gemini-codex-bridge": {
      "command": "/Users/you/Projects/gemini-codex-bridge/.venv/bin/gemini-codex-bridge",
      "args": ["stdio", "--read-only"]
    }
  }
}
```

## Tools

| Group | Tools |
|---|---|
| Tasks, plans & handoffs | `create_task`, `update_task_session`, `find_tasks`, `get_task`, `resolve_task`, `save_checkpoint`, `list_checkpoints`, `save_plan`, `read_plan` |
| Projects & context | `list_projects`, `get_project_context`, `search_project_group_memory` |
| Runs & review | `dispatch_plan`, `get_run`, `wait_for_run`, `cancel_run`, `resume_run`, `review_run` |
| Execution sessions | `list_codex_threads`, `bind_codex_thread`, `read_codex_history`, `archive_task_thread`, `list_agy_sessions`, `bind_agy_session`, `read_agy_history` |
| Subagents & Git worktrees | `collect_subagent_results`, `get_worktree_status`, `commit_task_worktree`, `merge_task_worktree`, `remove_task_worktree` |
| Multi-workspace files & checks | `workspace_inspect`, `workspace_list`, `workspace_search`, `workspace_read`, `workspace_read_slices`, `workspace_git_diff`, `workspace_write_file`, `workspace_edit_file`, `run_workspace_check`, `get_workspace_check`, `cancel_workspace_check` |
| Results, attachments & Drive | `browse_results`, `view_result_file`, `put_attachment`, `get_attachment`, `view_image_attachment`, `read_text_attachment`, `preview_drive_publish`, `get_drive_publish` |
| External memory (optional) | `search_project_memory`, `read_memory_record`, `retain_decision`, `memory_receipt` |

Full schemas and permission rules live in [bridge/server.py](bridge/server.py).

## Security & sandbox boundaries

- **Loopback-only HTTP:** The web panel and `/api/ui/*` enforce direct loopback connections and reject proxy/forwarded headers. Only expose the required OAuth and `/mcp` routes through your HTTPS tunnel.
- **Explicit per-task grants:** Remote callers are authenticated and checked per task (`read`, `plan`, `execute`, `history`, `private_history`, `memory`, `desktop_queue`). Local stdio uses trusted owner identity (pass `--read-only` when you only want inspection).
- **Sandboxed by default:** Codex runs in offline `workspace-write` sandbox mode and Antigravity runs under `agy acp --sandbox`. `desktop_queue` inherits the target Codex Desktop session's permissions—always verify target and grants before dispatching.
- **Path & approval hygiene:** Workspace tools open paths with `O_NOFOLLOW` and reject symlinks/traversal outside registered roots. Both Google Drive publishing and durable memory writes require local approval.

## Guides and verification

*Detailed guides under `docs/` are currently written in Simplified Chinese.*

[Desktop Queue](docs/desktop-queue.md) · [macOS App & Private Builds](docs/macos-app.md) · [Remote OAuth](docs/oauth-remote.md) · [External Memory & Drive Memory](docs/external-memory-integration.md) · [Google Drive Files](docs/google-drive-files.md) · [Chrome Extension](docs/chrome-extension.md) · [Troubleshooting](docs/troubleshooting.md) · [Design Plan](docs/PLAN.md) · [Glossary](docs/CONTEXT.md)

```sh
uv run --locked ruff check bridge tests native/build_apps.py native/menubar_config.py
uv run --locked ruff format --check bridge tests native/build_apps.py native/menubar_config.py
uv run --locked python -m unittest discover -s tests -v
node --test chrome-frames/*.test.js
```

Licensed under the [MIT License](LICENSE). This is an independent community project and is not affiliated with, endorsed by, or officially supported by Google, OpenAI, or Antigravity.
