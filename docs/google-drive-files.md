# Google Drive 桌面挂载与原件发布

| 用途 | 操作 |
|---|---|
| 小文件随任务传递 | 单件 4 MiB 以内的受支持文件用 `put_attachment` 或本机 `add-attachment`。用 `get_attachment`、`view_image_attachment`、`read_text_attachment` 查看。 |
| 在 Mac 上读取大文件 | 安装 Google Drive for desktop，将原件同步或下载到已登记的工作区。用工作区工具或 `view_result_file` 读取文本、图片和视频帧。占位文件可能被批量巡检跳过，必要时先下载到本机。 |
| 跨账号或客户端共享原件 | 在 Drive 桌面挂载建立单独的发布目录，由本机桥接发布选定原件。获授权的客户端可从 Drive 或文件选择器打开原件。 |

### 按附件编号处理多张图

逐张用 `view_image_attachment` 看图，在定稿的 `assets.inputs` 中为各 `attachment_id` 记录单独的 `instruction`。`assets.outputs` 用 `name` 和 `source_ids` 声明必交的小附件，能在验收时核对派生图的来源。用 `get_run` 查返回的附件编号并重新查看产出。对于超过 4 MiB 的图像或视频，在定稿里约定落盘路径，再按下文发布原件。

## 配置

由挂载所属的 macOS 登录用户运行发布器。在桥接 TOML 的第一个表前配置一个已存在、独立于所有工作区和状态目录的发布目录。可选暂存目录必须是同一挂载上的私有同级目录。

```toml
drive_mirror_dir = "~/Library/CloudStorage/GoogleDrive-ACCOUNT/My Drive/BridgeOutputs"
# drive_mirror_staging_dir = "~/Library/CloudStorage/GoogleDrive-ACCOUNT/My Drive/BridgeStaging"
drive_mirror_keep = 5
```

## 按任务发布

任务初始策略为 `off`。示例中 `TASK_ID` 为任务编号，路径相对于主工作区。

```sh
uv run --locked gemini-codex-bridge drive-policy TASK_ID manual \
  --root delivery/review --alias review
uv run --locked gemini-codex-bridge drive-publish TASK_ID \
  --path delivery/review/preview.png --path delivery/review/demo.mp4
```

核对预览的 `local_destination`、`files`、`skipped` 和 `confirmation`。用相同路径重跑 `drive-publish` 并附上 `--confirm CONFIRMATION` 入队。相同确认值默认返回同一发布，需另开一次可用新 `--request-key`。远程 MCP 的 `preview_drive_publish`、`get_drive_publish` 可供预览和查状态。

`drive-policy TASK_ID auto --root delivery/review` 可在运行成功结算时从已验收附件及该任务独占交付目录的产出中选取原件。在定稿写明大图和视频的落盘路径，让产出索引找到它们。私有任务的工作区原件仍须由本机所有者手动逐批批准。

| 文件 | 默认单件上限 |
|---|---|
| PNG、JPG、JPEG、WebP、PDF | 20 MiB |
| GIF | 30 MiB |
| MP4、MOV | 100 MiB |
| 验收 Markdown | 1 MiB |

手动发布可用 `--large-video` 为一个 MP4 或 MOV 放宽到 512 MiB，预览和确认均需传参。自动发布每轮最多 20 件、250 MiB，手动每批最多 20 件、512 MiB。

## 同步和清理

- 用 `uv run --locked gemini-codex-bridge drive-publisher --once` 本机处理一批，或单独运行 `drive-publisher` 持续处理。可通过 [macOS 应用](macos-app.md) 启动常驻发布器。
- `drive-status TASK_ID PUBLISH_ID` 查看发布状态。`local_ready` 表示本机挂载已提交，跨端交付还需从接收账号打开原件核对。每份清单保存 SHA-256，原件在同一任务的 `files/` 中去重。挂载不可用时可等待退避，必要时用 `drive-retry PUBLISH_ID` 重新排队。
- 用 `drive-pin PUBLISH_ID` 固定归档。默认保留最近五次成功发布、指针引用和固定版本。较旧且满七天的可清理副本出现在 `drive-prune TASK_ID` 预览。暂停发布器后，用 `drive-prune TASK_ID --apply CONFIRMATION` 执行指定预览，再恢复发布器。
