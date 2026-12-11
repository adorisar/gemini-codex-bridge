<div align="center">
  <img src="docs/assets/logo.png" alt="Gemini Codex Bridge 项目图标" width="360">
  <h1>Gemini Codex Bridge</h1>
  <p><strong>赛博包工头-噢，基米</strong></p>
  <p><a href="README.md">English</a> | <a href="README_CN.md">简体中文</a></p>
  <p>
    <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+"></a>
    <a href="LICENSE"><img src="https://img.shields.io/github/license/adorisar/gemini-codex-bridge" alt="MIT License"></a>
    <a href="https://github.com/adorisar/gemini-codex-bridge/actions/workflows/ci.yml"><img src="https://github.com/adorisar/gemini-codex-bridge/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
    <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-stdio%20%7C%20Streamable%20HTTP-2C6949" alt="MCP stdio 与 Streamable HTTP"></a>
  </p>
</div>

**面向 macOS 桌面端（macOS-first）的 MCP 桥接服务：让 Gemini 负责聊需求、审方案、盯进度，让本机 Mac 上的 Codex 和 Antigravity 闷头写代码。**

平时跨多个 AI 干活最头疼的，就是网页关了、额度满了或者切了窗口，上下文和进度全断掉。这个项目把任务、定稿版本、执行记录、附件和权限全存在本机 SQLite 里——你在 Gemini 敲定方案派出去，回头在任意授权会话里都能接着看报告、查改动、点验收。

```mermaid
flowchart LR
    Gemini["Gemini（网页 / 桌面端）"] <-->|"OAuth + Streamable HTTP"| Bridge
    Local["Codex / Antigravity / 本机 MCP"] <-->|"stdio"| Bridge
    Panel["本机 Web 面板 (:8376/ui)"] <--> Bridge

    Bridge["桥接与后台 Worker (macOS)"] <--> State[("本机 SQLite")]
    State -->|"只读快照"| Menu["macOS 菜单栏与系统通知"]

    Bridge -->|"直接巡检 / 编辑 / 白名单自检"| Work["登记工作区与 Git Worktree"]
    Bridge -->|"app-server（离线沙箱）"| Sandbox["Codex Sandbox"]
    Bridge -->|"codex queue（授权投递）"| Desktop["Codex Desktop"]
    Bridge -->|"acp --sandbox"| ACP["Antigravity"]
    Sandbox <--> Work
    Desktop <--> Work
    ACP <--> Work

    Bridge -.->|"可选 stdio"| Memory["外部记忆 MCP（如 Hikari）"]
    Local -.->|"并列挂载"| Memory
    Bridge -.->|"已批准原件 / 笔记"| Drive["Google Drive 桌面挂载"]
    Drive -.->|"读取大文件与共享记忆"| Gemini
```

## 能做什么

- **三种执行方式统一排队**：日常改代码走 **Codex 离线沙箱**（`codex app-server`）；需要联网、Git Push 或操作桌面软件时，经授权切到 **Codex Desktop Queue**（`codex queue`）；也可以指定交给 **Antigravity**（`agy acp --sandbox`）。三者共用并发上限和会话互斥锁。
- **Git Worktree 并行子 Agent**：拆多个互不冲突的子任务并开启 `use_worktree=true`，几个 Codex 同时在不同 worktree 里干活，跑完汇总结果、各自跑测试、逐个合并回主分支。
- **多工作区直接摸底与自检**：可以同时登记多个本地项目。Gemini 不用专门起 Codex 就能直接看目录树、按行/符号切片读代码、看 `git diff`、做精准编辑，以及跑白名单里的 lint/测试脚本。
- **断线自动对账 + 归还桌面写锁**：哪怕中途断连或丢回执，Worker 会从本机 Codex rollout 日志自动对账；跑完立刻 `thread/unsubscribe` 释放线程占用，Codex 桌面端随时能无缝接着聊。
- **多图修改、媒体预览与 Google Drive 大文件**：4 MiB 以内的小文件走 MCP 附件直传（支持多张图分别写修改指令 + SHA-256 溯源），支持 FFmpeg 视频抽帧和 macOS Swift 画面文字识别；超过 4 MiB 的大图、视频或原件直接发布到 **Google Drive 桌面挂载**，网页端和桌面端都能原画质读取。
- **macOS 原生体验**：自带本机项目管理与交接面板（`/ui`）、轻量原生菜单栏（每两秒只读扫一次 SQLite）、原生系统通知（点完成通知自动复制查收词切回 Gemini），以及一键 SQLite 快照备份。
- **可选记忆系统，不绑死任何方案**：默认不装任何记忆也能完整运行。想让 Gemini、Codex、Antigravity、Claude、Cursor 共享长期记忆时，**最轻的办法是直接拿 Google Drive 云盘目录存 Markdown 记忆**（零额外服务），也可以接入独立的外部记忆 MCP（如 Hikari、Basic Memory、Graphiti）。

> **关于浏览器插件（`chrome-frames/`）**：这个扩展我自己平时用得很少，**目前功能非常不完善**，只做了基础的 Gemini 网页端实验验证。想在其他网页端用的话需要自己改选择器做适配，详见 [Chrome 实验扩展与适配](docs/chrome-extension.md)。

## 两分钟跑起来

准备一台装有 Python 3.12+、`uv`、Git 且已登录 `codex` CLI 的 Mac。把仓库放在固定目录，指向一个**已存在**的项目目录初始化：

```sh
uv sync --locked
uv run --locked gemini-codex-bridge init --workspace "$HOME/Projects/example-project"
uv run --locked gemini-codex-bridge up --http
```

保持 `up --http` 运行，浏览器打开 `http://127.0.0.1:8376/ui` 就能看到管理面板。`init` 会在 `~/.config/gemini-codex-bridge/config.toml` 生成最小配置（不会覆盖已有文件）；多实例可在子命令前加 `--config PATH`。完整可选项见 [config.example.toml](config.example.toml)，菜单栏和自用命名构建见 [macOS 原生应用指南](docs/macos-app.md)。

## 接入各个客户端

### Gemini 网页端

在桥接配置文件里加上 `[oauth]`，用 `up --http` 重启，再把你的专用 HTTPS 域名反代到 `127.0.0.1:8376`：

```toml
[oauth]
mode = "local"
issuer = "https://bridge.example.com"
resource = "https://bridge.example.com/mcp"
```

在 Gemini 的自定义 MCP 应用里填好 `resource` 地址（本机配对模式把 Client ID 和 Secret 留空），配对页跳出一次性编号后在 Mac 终端跑 `uv run --locked gemini-codex-bridge approve-link CODE` 放行即可。路由细节和外部 OAuth 见 [远程 OAuth](docs/oauth-remote.md)。

### Codex

加进 `~/.codex/config.toml`（路径换成你本机仓库里的 `.venv` 绝对路径）：

```toml
[mcp_servers.gemini_codex_bridge]
command = "/Users/you/Projects/gemini-codex-bridge/.venv/bin/gemini-codex-bridge"
args = ["stdio"]
```

### Antigravity

合并到 `~/.gemini/config/mcp_config.json` 的 `mcpServers` 后刷新 `/mcp`（下面是只读接入示例；如果想让桥接反过来派发任务给 Antigravity，在桥接配置里加一行 `agy = ["agy", "acp", "--sandbox"]`）：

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

| 分组 | 工具 |
|---|---|
| 任务、定稿和接续 | `create_task`、`update_task_session`、`find_tasks`、`get_task`、`resolve_task`、`save_checkpoint`、`list_checkpoints`、`save_plan`、`read_plan` |
| 项目组与上下文 | `list_projects`、`get_project_context`、`search_project_group_memory` |
| 派发、运行与验收 | `dispatch_plan`、`get_run`、`wait_for_run`、`cancel_run`、`resume_run`、`review_run` |
| 执行会话 | `list_codex_threads`、`bind_codex_thread`、`read_codex_history`、`archive_task_thread`、`list_agy_sessions`、`bind_agy_session`、`read_agy_history` |
| 子 Agent 与 Git Worktree | `collect_subagent_results`、`get_worktree_status`、`commit_task_worktree`、`merge_task_worktree`、`remove_task_worktree` |
| 多工作区文件与自检 | `workspace_inspect`、`workspace_list`、`workspace_search`、`workspace_read`、`workspace_read_slices`、`workspace_git_diff`、`workspace_write_file`、`workspace_edit_file`、`run_workspace_check`、`get_workspace_check`、`cancel_workspace_check` |
| 成果、附件与 Drive | `browse_results`、`view_result_file`、`put_attachment`、`get_attachment`、`view_image_attachment`、`read_text_attachment`、`preview_drive_publish`、`get_drive_publish` |
| 外部记忆（可选） | `search_project_memory`、`read_memory_record`、`retain_decision`、`memory_receipt` |

各工具的参数和权限定义见 [bridge/server.py](bridge/server.py)。

## 安全与沙箱边界

- **HTTP 只绑回环**：面板和 `/api/ui/*` 只接受本机直连，带代理转发头直接 `403`。公网反代只放行 OAuth 和 `/mcp` 所需路径。
- **逐任务精细授权**：远程调用按任务核对 `read`、`plan`、`execute`、`history`、`private_history`、`memory`、`desktop_queue`；本机 stdio 默认所有者身份，只查不改可加 `--read-only`。
- **默认沙箱隔离**：Codex 默认无网 `workspace-write` 沙箱，Antigravity 强制 `acp --sandbox`。切到 `desktop_queue` 会继承桌面会话本身的权限，派发前务必核对目标。
- **路径与写入兜底**：文件工具全程 `O_NOFOLLOW`，拒绝越界和软链穿越；Google Drive 发布和长期记忆写入都需要本机确认。

## 进阶文档与验证

[Desktop Queue](docs/desktop-queue.md) · [macOS 应用与自用构建](docs/macos-app.md) · [远程 OAuth](docs/oauth-remote.md) · [外部记忆与云盘记忆](docs/external-memory-integration.md) · [Google Drive 文件读写](docs/google-drive-files.md) · [Chrome 实验插件](docs/chrome-extension.md) · [排障与备份](docs/troubleshooting.md) · [设计索引](docs/PLAN.md) · [术语表](docs/CONTEXT.md)

```sh
uv run --locked ruff check bridge tests native/build_apps.py native/menubar_config.py
uv run --locked ruff format --check bridge tests native/build_apps.py native/menubar_config.py
uv run --locked python -m unittest discover -s tests -v
node --test chrome-frames/*.test.js
```

本项目基于 [MIT License](LICENSE) 开源。为独立社区项目，与 Google、OpenAI 或 Antigravity 无任何隶属、背书或官方支持关系。
