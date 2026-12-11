# Chrome 实验扩展

> **目前实际用得很少，功能非常不完善，仅作实验参考。** 现有 DOM 选择器面向 Gemini 网页，页面更新可能使收图或提醒失效。其他网页端可以从下方入口自行适配。

## 安装和状态密钥

先配置 [Gemini 的远程 OAuth](oauth-remote.md)，并准备专用桥接 HTTPS 域名。在项目目录生成解压版。可选的 `--chat /u/0/app/CHAT_ID` 会为一个 Gemini 聊天预先启用收图。

```sh
uv run --locked python chrome-frames/install.py \
  --origin https://bridge.example.com \
  --destination "$HOME/.local/share/gemini-codex-frames"
```

在 `chrome://extensions` 开启开发者模式，选择「加载已解压的扩展程序」并选择生成目录。重新生成后点「重新加载」，再刷新 Gemini 标签页。打开目标对话，在扩展弹窗按会话启用自动收图。

若需要任务提醒，在本机运行 `uv run --locked gemini-codex-bridge events-token`，将输出密钥填入扩展弹窗的「桥接状态密钥」。用 `get_task` 找到任务编号，在要接收提醒的对话中保存 `task_id`。扩展后台持有密钥，并经鉴权请求桥接的 `/events`。替换密钥或执行 `events-token --revoke` 会立即使旧密钥失效。代理需保留该路由的鉴权头和流式响应。

## 工作原理与移植入口

- MCP 的 `view_result_file` 或 `view_image_attachment` 在本机 OAuth 模式下可返回同源、短时有效的 JPEG 预览。扩展检查链接的域和路径，在启用了收图的原对话中附回图片。发送前复查聊天、输入框、附件和生成状态，已有草稿优先。
- 扩展按绑定任务显示完成、失败、等待输入和等待额度的状态。点击「填入当前草稿」才会把摘要写进空输入框，由用户确认发送。
- 适配其他客户端时，修改 [install.py](../chrome-frames/install.py) 生成的 `manifest.json` 中 `content_scripts.matches`，保留仅访问桥接域名的 `host_permissions`。在 [shared.js](../chrome-frames/shared.js) 调整会话地址解析与存储范围，在 [receive.js](../chrome-frames/receive.js) 调整回复、编辑器、附件和发送按钮的选择器。按需同步 [popup.js](../chrome-frames/popup.js)。
- 使用测试对话验证切换聊天、保留草稿、重复链接和鉴权失效。确认事件密钥只在后台代码持有。运行 `node --test chrome-frames/*.test.js` 检查已有的聊天隔离和状态流行为。

原件和大文件建议经 [Google Drive 桌面挂载](google-drive-files.md) 交换。
