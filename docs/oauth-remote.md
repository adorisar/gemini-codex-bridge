# Gemini 网页远程 OAuth

桥接 HTTP 服务监听 `127.0.0.1:8376`，端口以配置为准。为 Gemini 用一个专用 HTTPS 域名，通过反向代理或隧道转到该端口。保留公网 Host 和 Authorization 头，并支持流式响应。公网代理仅放行接入所需路由，本机面板和管理 API 保留在回环。

## 本机配对模式

```toml
[oauth]
mode = "local"
issuer = "https://bridge.example.com"
resource = "https://bridge.example.com/mcp"
```

重启桥接并开启 `up --http`。转发 `/mcp`、`/.well-known/oauth-protected-resource`、`/.well-known/oauth-protected-resource/mcp`、`/.well-known/oauth-authorization-server`、`/pair/` 和服务元数据声明的授权、注册、令牌和撤销端点。使用实验扩展时还需转发 `/preview/` 和 `/events`。本机配对也有操作页，按 [路由实现](../bridge/web_entry.py) 放行配对请求。

在 Gemini 的自定义 MCP 应用填写完整 `resource`，客户端 ID 和密钥留空。只批准自己刚发起且核对了回调地址的配对请求。拿到一次性编号后，在 Mac 执行下列命令，再回到配对页继续。配对请求十分钟后失效。

```sh
uv run --locked gemini-codex-bridge approve-link CODE
```

已配对连接使用工作区所有者身份。访问令牌和刷新令牌绑定当前资源，撤销刷新令牌会撤销关联的访问令牌。配对与令牌状态保存在私有运行目录的 `oauth.sqlite`。

## 自有 OAuth 签发者

外部授权服务器需要兼容客户端 OAuth 流程并发出含 `sub`、`exp`、`bridge` scope 和目标 MCP 受众的签名 JWT。桥接使用配好的 JWKS 验证 RS256 或 ES256。用 `principal ISSUER SUBJECT` 生成授权主体，再按需填写允许创建任务的主体。

```toml
[oauth]
issuer = "https://id.example.com"
jwks = "https://id.example.com/.well-known/jwks.json"
resource = "https://bridge.example.com/mcp"
creators = ["IDENTITY_FROM_PRINCIPAL_COMMAND"]
```

桥接的公网域名需转发 `/mcp` 和资源发现端点。由外部授权服务器托管它自己的端点。把完整资源 URL 添加到 Gemini，如果签发者要求预注册客户端则使用其提供的客户端配置。

可使用 `grant TASK_ID PRINCIPAL read plan execute` 逐任务赋权，历史、外部记忆和桌面投递可单独授予。只传任务和主体会撤销该主体的任务授权。按信任范围区分实例和登记工作区。 [Google 的 MCP OAuth 指南](https://developers.google.com/connected-apps/mcp/oauth)
