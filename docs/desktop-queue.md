# Codex Desktop Queue

默认的 `delivery_mode="sandbox"` 通过私有 Codex App Server 执行代码与文件任务。GUI、桌面应用导出或需要桌面会话权限的工作，可以在用户授权后交给 `delivery_mode="desktop_queue"`。队列执行沿用目标 Codex Desktop 会话的工具、权限和审批。

## 配置与派发

1. 在同一 Mac 用户下登录 Codex Desktop，安装支持 `codex queue` 的官方 CLI。核对 CLI 的实际绝对路径，它需要位于登记工作区之外。在桥接 TOML 顶层配置后重启桥接。

   ```toml
   codex_desktop_cli = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
   desktop_queue_wake = true
   # default_desktop_queue = true
   ```

2. 在目标登记工作区的 Codex Desktop 打开会话。调用 `bind_codex_thread`，带上任务编号、当前绑定版本、线程 UUID 和固定请求键。符合条件的未绑定 Worktree 任务也可由 Desktop Queue 创建线程。
3. 在本机 `http://127.0.0.1:8376/ui` 的任务桌面投递开关核对目标和身份。也可通过 CLI `grant` 逐任务管理，调用时同时传入需要保留的已有权限。启用 `default_desktop_queue` 后，所有者创建或绑定 Codex 任务时可自动获得权限，面板上的显式关停会继续生效。
4. 确认定稿后，调用 `dispatch_plan` 并显式指定 `delivery_mode="desktop_queue"`。带上当前计划和绑定版本。需要验收桌面产物时，在定稿中约定其工作区输出路径，用 `get_run` 查看 `report.produced_files`。

## 运行与异常

Worker 通过 `codex queue --thread UUID --message MESSAGE` 投递，CLI 回执会记入 `desktop_queued` 事件。桥接从投递之后的轮次寻找本次 run 标记。回执丢失或队列尚未被消费时，先核对桌面队列与原线程。超出等待窗口会进入 `uncertain` 并继续只读核对。

私有 App Server 占用线程时，先释放订阅，等待它归还线程写锁。沙箱返回 `thread_locked` 时，也可在确认桌面投递权限后使用新计划切换方式。需要停止已排队或正在运行的桌面工作时，在 Codex Desktop 移除队列项或停止轮次，再按 [错误处理](error-handling.md) 核对结果。桌面线程的历史及私有成果适用 [会话和历史授权](session-binding.md)。

Codex、Antigravity ACP 和 Desktop Queue 共用 `max_concurrent_runs`，默认 3，范围 1–8。同一个任务或同一个已知会话同时只执行一轮。不同工作树和执行会话可以并行。
