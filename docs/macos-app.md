# macOS 原生应用和自用构建

原生应用提供菜单栏、UserNotifications 和 stdio／CLI 启动入口。启动器作为原生父进程保留，向桥接透传参数、标准流和退出状态，并转发 SIGTERM、SIGINT。应用从源码目录对应的 Python 环境运行。

## 构建和验证

在装有 Xcode Command Line Tools 的 Mac 上，从项目根目录运行。

```sh
uv sync --locked
uv run --locked python native/build_apps.py --dest "$PWD/build"
bridge_app="$PWD/build/Gemini Codex Bridge.app"
codesign --verify --strict "$bridge_app"
"$bridge_app/Contents/MacOS/gemini-codex-bridge-app" --help
```

默认包名为 `Gemini Codex Bridge.app`，可执行文件为 `gemini-codex-bridge-app`，Bundle ID 为 `io.github.adorisar.gemini-codex-bridge`。默认图标来自 `native/icons/gemini-codex-bridge.icns`，签名默认为 ad hoc。省略 `--dest` 时，构建目标是当前用户的 `~/Applications`。构建器发现同名应用会停止。使用 `--identity` 可以选择已有签名身份。

## 菜单栏、通知与常驻

先启动桥接 `up --http`，并按需在私有配置中启用通知。

```toml
macos_notifications = true
# 使用自定义位置或名称时，指定实际的可执行文件。
# macos_notifier = "~/Applications/Gemini Codex Bridge.app/Contents/MacOS/gemini-codex-bridge-app"
```

应用默认使用 `~/.config/gemini-codex-bridge/config.toml`。把以下命令中的路径替换成实际值。快照命令可从终端检视 SQLite 中的运行状态、本机端口和可生成的验收指令。

```sh
bridge_bin="$bridge_app/Contents/MacOS/gemini-codex-bridge-app"
bridge_config="$HOME/.config/gemini-codex-bridge/config.toml"
"$bridge_bin" --menubar-snapshot --config "$bridge_config"
"$bridge_bin" --menubar --config "$bridge_config"
```

在 macOS 的「系统设置 → 通知」允许该应用，并从菜单栏运行「测试完成提醒」。菜单可打开本机面板，也可从运行记录复制查收词并切到 Gemini。macOS 的文件权限按应用和签名身份管理，遇到文件访问提示时，核对应用所在位置、签名及实际访问的项目或云盘目录。

需要登录时常驻可按以下参数登记用户级 LaunchAgent。对于主桥接和发布器，`ProgramArguments` 第一个元素填应用中可执行文件的绝对路径。用独立的 `Label`，并把实际 Bundle ID 放在 `AssociatedBundleIdentifiers` 中。菜单栏需在当前图形会话中运行。

| 服务 | ProgramArguments 后续元素 |
|---|---|
| 主桥接 | `--config`、配置绝对路径、`up`、`--http` |
| 菜单栏 | `--menubar`、`--config`、配置绝对路径 |
| Drive 发布器 | `--config`、配置绝对路径、`drive-publisher` |

检查 plist 用 `plutil -lint PATH`，登记用 `launchctl bootstrap "gui/$(id -u)" PATH`，状态用 `launchctl print "gui/$(id -u)/LABEL"`。替换二进制前等队列空闲，并用 `launchctl bootout "gui/$(id -u)/LABEL"` 停止对应注册。

## 方案 A 自用覆盖层

保留同一套源码，把自用名称、签名、外部记忆命令、运行配置和 LaunchAgent 留在私人配置或构建脚本中。下面的命令在仓库的忽略目录构建名为 `赛博包工头-噢，基米` 的应用，菜单栏采用应用的显示名。

```sh
uv run --locked python native/build_apps.py \
  --dest "$PWD/build/private" \
  --app-name "赛博包工头-噢，基米" \
  --executable "cyber-foreman" \
  --bundle-id "com.example.private.cyber-foreman"
```

以后替换已有自用部署时，将示例 Bundle ID 改为现用私有标识，保持应用名和可执行文件匹配现有配置。可传 `--icon PRIVATE_ICON.icns` 选用自己的图标，或用 `--bridge-executable PATH` 指向相同源码的另一套 Python 环境。自用配置中的 `macos_notifier` 和旧 `hikari` 字段可继续使用。外部记忆由其原有 stdio 服务承担。 [外部记忆集成](external-memory-integration.md)
