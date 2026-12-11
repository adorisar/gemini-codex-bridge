# 外部记忆接入与跨基座共享指南

桥接自带的 SQLite 只管「当前项目的任务、定稿、运行记录和附件」，默认**不绑定任何记忆系统**。如果你想让 **Gemini、Codex、Antigravity、Claude、Cursor** 共用一套跨任务长期记忆，下面有三种从轻到重的接法，按自己习惯选一种即可。

| 方案 | 适用场景 | 额外服务 | 网页端 Gemini 能否直接读 |
|---|---|---|---|
| **方式一：Google Drive 云盘记忆** | 最轻量、零运维，用 Markdown 记项目决策和约定 | 不需要 | 可以（直接从云端硬盘添加 / 检索） |
| **方式二：多端并列挂载独立记忆 MCP** | 已有独立记忆服务（如 Hikari、Basic Memory、Graphiti） | 运行记忆 MCP | 本地客户端直连，网页端配合方式三 |
| **方式三：接入桥接 `memory_server`** | 需要远程 Gemini 网页端通过本桥接查记忆、提议留存 | 兼容桥接约定 | 可以（走桥接 MCP 工具） |

## 方式一：直接用 Google Drive 当共享记忆库（零服务，最推荐上手）

不想折腾数据库和额外进程时，直接用 **Google Drive 桌面端挂载目录**存 Markdown 就是最省心的跨基座记忆方案：

1. **在云盘建一个专用记忆目录**（与代码仓库、桥接 `state` 分开）：
   ```text
   ~/Library/CloudStorage/GoogleDrive-ACCOUNT/My Drive/AI-Memory/
   ├── example-project/
   │   ├── context.md      # 项目背景、架构约定
   │   ├── decisions.md    # 重要技术决策（带日期和原因）
   │   └── handoff.md      # 最近一次跨会话交接摘要
   └── global-prefs.md     # 跨项目通用偏好
   ```
2. **本机客户端怎么用**：
   - 把 `AI-Memory` 目录登记到桥接的 `extra_workspaces`（或通过 Web 面板登记为只读/读写工作区），Codex、Antigravity 和通过桥接连入的 Gemini 就能直接用 `workspace_read` / `workspace_search` 查阅。
   - Codex、Claude Code、Cursor 等本地工具也可以直接读写这份本地云盘目录。
3. **网页端 Gemini 怎么用**：
   - 网页版或手机端 Gemini 无法直连本地私有数据库，但可以直接通过「从云端硬盘添加」或 Workspace 检索读取同一份 `decisions.md` / `context.md`。
4. **进阶玩法（云盘 + 语义检索）**：
   - 像 [Basic Memory](https://github.com/basicmachines-co/basic-memory) 这类以本地 Markdown 为底层的记忆 MCP，可以直接把它的笔记库目录设在 Google Drive 同步目录里——本地客户端享受结构化/语义检索，网页端照样能从云盘直接读原文件。
5. **避坑小贴士**：
   - 云盘同步有延迟，尽量让**一个主客户端写、其他客户端读**，避免两端同时改同一个 Markdown 产生冲突副本；批量巡检前确认文件已从云端下载到本地（不是未下载占位符）。

## 方式二：多基座并列挂载独立记忆 MCP

如果你已经用着独立的记忆 MCP（比如 **Hikari**、[Basic Memory](https://github.com/basicmachines-co/basic-memory)、[MCP Memory Service](https://github.com/doobidoo/mcp-memory-service) 或 [Graphiti](https://github.com/getzep/graphiti)），最干净的做法是**不要把记忆塞进本桥接代码里**，而是让每个本地客户端在自己的 MCP 配置里，把「本桥接」和「记忆 MCP」并列挂上：

- **Codex**：在 `~/.codex/config.toml` 同时配置 `[mcp_servers.gemini_codex_bridge]` 和 `[mcp_servers.your_memory]`。
- **Antigravity / Claude 桌面端 / Cursor**：在各自的 `mcp_config.json` / `mcp.json` 的 `mcpServers` 里并列写两项。
- **多端并发防锁库**：
  - 支持本地 HTTP Daemon 的记忆服务（如 Graphiti、MCP Memory Service），建议统一跑一个 `127.0.0.1` 守护进程，纯 stdio 宿主用 `npx mcp-remote` 接入，避免多个 stdio 进程抢同一个本地库锁。
  - 纯 stdio + 本地文件型记忆服务（如 Basic Memory），建议主客户端读写、其他客户端开只读模式（如 `BASIC_MEMORY_READ_ONLY=true`）。

## 方式三：接入桥接 `memory_server`（让远程 Gemini 网页端也能查）

如果你想在 **Gemini 网页端**直接通过本桥接调用 `search_project_memory`、`read_memory_record` 和 `retain_decision`，在桥接配置顶层（第一个 `[section]` 之前）配置 `memory_server` 命令即可：

```toml
memory_server = ["~/bin/project-memory-mcp", "stdio"]
```

- **向后兼容**：旧配置里的 `hikari = [...]` 仍然有效；如果省略 `memory_server` 会沿用 `hikari`，显式写 `memory_server = []` 则关闭外部记忆。
- **优雅降级**：未配置时，项目接棒和所有主流程正常工作，记忆列表为空；只有计划里显式写了 `required_memory` 时，Worker 才会等待取回原记录。
- **审阅写回**：客户端用 `retain_decision` 提交的只是候选记录，必须由本机所有者用 `show-decision ID` 核对、再用 `approve-decision ID` 正式写入。

### 桥接调用的 5 个 stdio 工具约定

桥接每次调用都会传入 `repository`（主工作区绝对路径），外部适配器负责把它映射到对应的项目范围：

| 工具名 | 最小约定 |
|---|---|
| `recall` | 接收 `repository`、`query`，返回 `records` 数组（含 `document_id`、`summary`、来源，已被更正的条目可标 `superseded`） |
| `read_document` | 接收 `repository`、`document_id`，返回原文、证据和更正关系 |
| `retain` | 接收 `repository`、`event_id`、`summary`、`observed_at`、`evidence`、`evidence_sha256`、`reviewed`、`kind`、`status`、`origin`，写入已审阅决定并返回回执 |
| `receipt` | 接收 `repository`、`document_id`，用于丢回执后核对已有记录 |
| `status` | 可选诊断接口，返回已登记项目的后端状态 |

**Hikari 参考示例**：如果本机已有独立的 Hikari 部署，直接把你原配置里的完整启动命令填进 `memory_server`（或沿用旧 `hikari` 键），安装、索引和运行数据继续由原部署管理，本开源仓库不打包也不包含 Hikari 源码：

```toml
memory_server = ["~/bin/hikari-memory-mcp", "codex"]
```

## 可复用的跨基座 `SKILL.md` 片段

把下面这段规则放进支持 Skill / Rules 的客户端（工具名按你实际注册的替换），就能让多个基座按同一套纪律读写记忆：

```markdown
---
name: project-memory
description: 读取项目长期记忆并在确认后提议留存关键决定。
---

- 开始重要改动前，先查对应项目的长期记忆（外部记忆 MCP 或云盘里的 decisions.md / context.md）。
- 召回内容只当背景参考；准备依赖某条结论前，先核对原文、时间和是否已被更正。如果记忆和当前代码或定稿冲突，以本地代码和当前定稿为准。
- 只把「经过验证、值得跨任务复用」的决定写入或提议留存，绝不存密钥、Token 或一次性临时日志。
- 未配置外部记忆时，直接沿用当前任务定稿、检查点和本地仓库证据，不要报错卡住。
```
