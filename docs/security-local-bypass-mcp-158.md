# 本机旁路与 MCP 命令启动加固（issue #158）

> 报告：DNS-rebinding web page runs commands through `POST /api/mcp/test`
> 代码入口：`backend/modules/auth/middleware.py`、`backend/app.py::websocket_endpoint`、
> `backend/modules/mcp/stdio_policy.py`
> 回归：`tests/test_auth_middleware.py`、`tests/test_mcp_stdio_launch_guard.py`

## 1. 问题本质

单用户模式下「本机直连免登录」是有意设计（桌面版开箱即用）。判定原先只看两件事：
对端 IP 是回环、且没有代理转发头。这两件事都不足以证明「请求来自用户自己打开的界面」：

- **DNS rebinding**：攻击者页面把自己的域名解析到 `127.0.0.1`，浏览器认为它与 API
  同源，`CORSMiddleware(allow_origins=[])` 完全失效（同源不触发预检）。对端 IP 仍是回环。
- **WebSocket**：`/ws/chat` 不受 CORS 约束，任何网页都能直接握手，且原先没有任何
  Origin 校验。这条路径连 rebinding 都不需要。

拿到本机管理员身份后，`POST /api/mcp/test` 是最短的落地路径：它把请求体里的
`command`/`args` 直接交给 `stdio_client` 启动子进程，唯一防线是一份子串黑名单
（`rm`、`;`、`|` …）。`python3 -c <code>` 不含任何被禁子串，因此可以执行任意代码。

同一根因还覆盖 `/api/settings`（明文返回 provider 密钥）、`/api/chat/sessions/{id}/export`、
`PUT /api/mcp/registry`（写进 `config.json`，重启自动拉起）、`POST /api/auth/setup`
（未设密码时可直接设管理员密码）等入口——**一个旁路，181 个出口**。

## 2. 修法

### 2.1 旁路判定加 Host（HTTP 全量收口）

`_is_local_request()` 现在要求三件事同时成立：回环对端、无转发头、**Host 是回环名**。

| 位置 | 作用 |
| --- | --- |
| `middleware.py::is_local_hostname` | 统一判定 `127.0.0.1` / `localhost` / `::1`，忽略端口与 IPv6 方括号 |
| `middleware.py::_is_local_request` | 所有 HTTP 旁路决策的唯一入口 |

因为 `permissions.get_current_user()`、`auth/router.py::setup_password()`、
`auth_status()` 都调用同一个函数对象，一处修改即覆盖全部 HTTP 路径。

### 2.2 WebSocket 单独加 Host + Origin

`app.py::websocket_endpoint` 原先直接调用 `is_direct_local_client`，**不经过**
`_is_local_request`，所以必须单独修：

```python
is_local = (
    is_direct_local_client(client_ip, websocket.headers.keys())
    and is_local_hostname(websocket.url.hostname)
    and is_local_websocket_origin(websocket.headers.get("origin"))
)
```

`Origin` 缺失时放行（CLI / 桌面客户端等非浏览器客户端），此时仍受 Host 约束；
`Origin: null`、`file://`、非回环 host 一律拒绝。浏览器发起 WS 一定带 Origin，
因此跨站握手无法绕过。

### 2.3 stdio 命令：子串黑名单 → 结构性策略

新增 `backend/modules/mcp/stdio_policy.py`，删除 `McpConfigValidator.DANGEROUS_COMMANDS`。
判定改为结构性的，核心是**拒绝「内联代码」而不是拒绝解释器**，管理员路径与用户自建路径
共用同一份实现：

- `command` 必须是单个可执行文件，不得含 shell 元字符或「命令 + 参数」混写
  （带空格的真实路径如 `C:\Program Files\nodejs\node.exe` 仍然放行）；
- 任何宿主带内联代码参数一律拒绝：`python3 -c`、`node -e/-p/--eval`、`bash -c`、
  `powershell -Command/-EncodedCommand`、`osascript -e`、`npx -c/--call` …；
- 包装器链逐段判定：`env python3 -c`、`uv run python -c`、`cmd /d /c python -c` 都拦得住；
- 裸 shell（`sh`、`cmd` 无参数）拒绝——那不是 MCP server；
- 拒绝纯跳板与 Windows 脚本宿主：`sudo`、`xargs`、`timeout`、`mshta`、`rundll32` …；
- 拒绝可改写子进程加载行为的环境变量：`LD_PRELOAD`、`DYLD_INSERT_LIBRARIES`、
  `NODE_OPTIONS`、`PYTHONPATH` …（`env LD_PRELOAD=… ` 这种写法同样拦）。

**正常启动方式不受影响**（都有回归用例）：`npx -y pkg`、`uvx mcp-server-time`、
`python3 -m mod`、`cmd /d /c npx -y pkg`（Windows 必需形式）、`env FOO=1 uvx …`、
`bash launch.sh`、`powershell -File server.ps1`、`docker run -i --rm img`。
副作用是误杀消失：`--format=json` 这类正常参数原先会同时命中 `format` 和 `rm`。

**黑名单不是安全边界**，所以还加了两道：

| 位置 | 作用 |
| --- | --- |
| `connection.py::_establish_mcp_session` | 唯一的 spawn 收口，`assert_stdio_launch_allowed()`；注册表导入、自动重连、定时任务都必经此处 |
| `api/mcp.py::test_server` | stdio 测试要求 `confirm_command=true`，否则返回 `confirmation_required` + 命令原文，不启动进程 |

前端 `McpPanel.vue::handleTestServer` 收到 `confirmation_required` 后弹出确认框，
展示完整命令原文，用户确认后才带 `confirm_command` 重试。

### 2.4 收窄两处放大面

- `POST /api/mcp/test` 不再把任意未落库配置挂成常驻连接：只有**注册表里已保存且
  command/args/env 完全一致**的服务器才自动连接。
- `POST /api/mcp/import` 增加 `validate_registry`，避免把恶意命令写进 `config.json`。
- `POST /api/tools/execute` 增加 `INDIRECT_EXECUTOR_TOOLS`（`spawn`、`workflow_run`、
  `dynamic_workflow_run`、`external_coding_agent`）：这些工具会拉起子 agent / 外部编程
  代理，等于绕过 `exec` 的隐藏名单拿到执行能力。

## 3. 验证

```bash
.venv/bin/python -m pytest tests/test_auth_middleware.py tests/test_mcp_stdio_launch_guard.py -q
.venv/bin/python -m pytest tests/ -q          # 1445 passed（含本次新增 79 例）
cd frontend && npx vue-tsc --noEmit && npm run build
```

原始 PoC 复测（真实中间件 + 真实 `/api/mcp/test`，单用户默认值）：

| 请求 | 修复前 | 修复后 |
| --- | --- | --- |
| 回环 + `Host: rebind.attacker.test`，无 cookie | 200，命令执行 | **401**，未执行 |
| 回环 + 正确 Host + `confirm_command=true`，`python3 -c` | 200，命令执行 | 200，`Validation failed: Inline code execution…`，未执行 |
| 正常 stdio（`python3 -m …`），未确认 | 直接启动 | `confirmation_required` + 命令原文 |
| 正常 stdio，已确认 | 启动 | 启动（行为不变） |
| WS：回环 + `Origin: http://evil.example` | 进入管理员分支 | **4001** |
| WS：回环 + 本机 Origin / 无 Origin | 进入管理员分支 | 进入管理员分支（不变） |

WebSocket 另做了**真实网络握手**复测（uvicorn + 原始 socket，Host 与 Origin 独立控制，
挂载真实 `websocket_endpoint`）：

| Host | Origin | 结果 |
| --- | --- | --- |
| `rebind.attacker.test` | `http://rebind.attacker.test` | 101 后立即 **close 4001** |
| `rebind.attacker.test` | 无 | 101 后立即 **close 4001** |
| `127.0.0.1` | `http://evil.example` | 101 后立即 **close 4001** |
| `127.0.0.1` | `http://127.0.0.1` | 通过鉴权（后续因 harness 未跑 lifespan 报 500） |
| `127.0.0.1` | 无 | 通过鉴权（同上） |

`Origin: null`、`file://`、`http://localhost@evil.example`（userinfo 伪装）同样 4001。
「通过鉴权」的判据是越过了鉴权分支、停在 `app.state.shared`——harness 没有跑 lifespan，
与被测逻辑无关。

## 4. 部署注意

- **反向代理**：同机反代若不透传 `X-Forwarded-*` 且 Host 是公网域名，本机旁路会失效并
  要求登录。这是安全侧失败，属预期行为；需要免登录请把 Host 改写为回环名。
- **只绑 IPv6**：若改用 Starlette `TrustedHostMiddleware`，注意这版
  `parse_host_header` 对 IPv6 返回带方括号的 `[::1]`，`allowed_hosts` 需写 `"[::1]"`。
  当前实现自己判定，已覆盖该情况。
- **前端产物**：`frontend/dist` 已重新构建，否则打包版 UI 不会发送 `confirm_command`，
  stdio 测试会停在「需要确认」。
- 多用户模式不受影响：`local_admin_bypass_allowed()` 在多用户下恒为 False，
  回环请求同样要求有效会话。

## 5. 未覆盖 / 后续

- **exec / shell 工具面已单独审计，本次未改动**：`backend/modules/tools/command_guard.py`
  已有 `INLINE_CODE_PATTERN`（解释器内联代码）、命令替换 `$(...)`/反引号、heredoc、
  管道进 shell/解释器等判定，且仅在 `restrict_to_workspace` 下生效。它与 MCP 那份
  子串黑名单不是同一处代码，不存在本次报告的同型缺口；`exec` 本身也在
  `/api/tools/execute` 的隐藏名单内。改动它会影响正常聊天里的命令执行，故保持现状。
- `/api/settings` 仍明文返回 provider `api_key`（`settings/core.py` 注释即写明「不脱敏」）。
  旁路收口后不再是未授权读取，但「本机任意进程可读密钥」仍在；如需进一步收紧，
  应改为脱敏返回 + 单独的显式 reveal 接口。
- 策略挡的是「一行参数即任意代码」。已拿到本机管理员身份的攻击者仍可「先写脚本文件、
  再启动它」两步走——真正的边界是 Host/Origin 收口 + 界面确认，不是这份名单。
- 浏览器的 Local Network Access 对 WebSocket 的覆盖范围未实测；本修复不依赖浏览器行为。
