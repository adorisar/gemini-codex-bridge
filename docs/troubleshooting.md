# 排障与本机维护

| 现象 | 核对方式 |
|---|---|
| 面板不可访问 | 用同一配置运行 `up --http`，从 Mac 访问 `http://127.0.0.1:8376/ui`。若修改过端口则使用实际值。远程转发和不匹配的 Host 会被面板拒绝。 |
| Gemini OAuth 无法授权 | 核对资源 URL 和域名，确认反代保留 Host、Authorization，且发现端点和 OAuth 路由可访问。本机模式用新的一次性配对请求，外部签发者核对 audience、签名、scope 及 `creators`。 |
| 工作区不可见或绑定失败 | 确认目录已登记且实际存在。可从面板登记或在 `extra_workspaces` 配置。重名目录用完整路径。选实际线程或会话的工作目录。 |
| 投递仍在排队或等待额度 | 用 `get_run` 看状态和事件。同任务或同目标会话互斥，检查是否达到并发上限。额度待恢复时用保存的运行编号查看重试时间。 |
| 响应丢失或轮次结果不明 | 查询原 `run_id` 并核对目标会话、事件及输出。保留原请求键。桌面投递还要检查尚未消费的队列项。 |
| 等待输入 | 本机用 `questions` 查看问题，`answer QUESTION answers.json` 提交按问题 ID 索引的 JSON 字符串回答。桌面会话的审批在 Codex Desktop 中操作。 |
| 外部记忆暂无结果 | 确认 `memory_server` 或旧 `hikari` 命令可用，工作区在服务中已登记，调用者有任务记忆权限。显式依赖缺失时核对该记录和原项目。 |
| 通知或菜单栏无状态 | 检查菜单栏快照所用配置和状态库，核对 `macos_notifications` 与 `macos_notifier`。macOS 通知权限与应用位置、签名和 Bundle ID 有关。 |
| 工作区扫描跳过云盘内容 | 先通过 Finder 将源文件下载到 Mac。需要验收原件时，按发布清单核对 SHA-256。 |

查阅状态或验收文件时，工作区工具接受登记目录下的相对路径。批量检索有大小和条数上限，可缩小搜索范围或分批读取。用 `wait_for_run` 短等，超时回包中的 `event_cursor` 可供下一次续查。看到 `uncertain` 后先核实原轮次，`resolve-stopped RUN --evidence EVIDENCE` 只用于已经证实停止的运行。 [错误处理与恢复](error-handling.md)

要定位大文件或长日志中的相关段落，可以按行号用 `workspace_read` 分页，或用 `workspace_read_slices` 按关键字、符号或行区间批量读取。使用 `view_result_file` 查看图片、PDF 或短视频帧时，先从产出索引核对相对于正确工作区的路径。视频抽帧可配置 `result_ffmpeg`，图像文字检查可配置由 `native/inspect_frame.swift` 编译的本机程序。

用 `uv run --locked gemini-codex-bridge backup /absolute/private/path/snapshot.sqlite` 创建并验证一致快照。它包含任务、授权、运行记录和附件。恢复前停止调用同一配置的进程，备份原状态数据库，按同一用户和目录权限恢复。Codex 的完整对话和外部记忆原记录由各自服务管理。
