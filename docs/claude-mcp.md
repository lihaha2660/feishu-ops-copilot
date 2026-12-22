# Claude Code CLI + MCP 后端

OpsCopilot 的默认 `demo` 是离线确定性预演。要做真实模型推理时，首选的在线后端是 **Claude Code CLI Headless + 真正的 MCP stdio 工具服务**；`openai` 兼容网关作为备选保留。

本文说明它是怎样接入的、安全边界落在哪里、已验证到什么程度，以及如何排障。

## 1. 为什么不是“调用一个 Claude API”

这个后端复刻的是有工程价值的工作方式：**Claude Code 是负责推理与决定下一步查什么的代理，OpsCopilot 是提供受限取证工具并交付飞书卡片的宿主**。

- 不自带任何 Anthropic SDK，不在仓库里保存 Claude 凭据。
- `ClaudeCliAgent` 只启动本机已经安装、已经认证的 `claude` CLI。
- Claude Code 不是自由使用本机所有工具：它的内置工具被禁用，只允许调用 OpsCopilot 通过 MCP 暴露的四个只读工具。
- 工具不是进程内函数伪装成 MCP：`python -m opscopilot.mcp_server` 是独立子进程，通过标准 MCP stdio 协议与 Claude Code 通信。

```text
飞书群 / 本地预演
       │
CopilotService
  准入 → 输入防火墙 → 输入脱敏 → 最终脱敏 / 审计 / 会话
       │
ClaudeCliAgent
  │  stdin prompt
  └─► claude -p --output-format stream-json --tools "" --strict-mcp-config ...
          │
          │ MCP JSON-RPC over stdio
          ▼
      python -m opscopilot.mcp_server
          │
      ToolRegistry（统一出口脱敏）
          ├─ search_logs
          ├─ query_readonly ─► 四层只读 SQL 守卫
          ├─ recent_changes
          └─ get_service_health
          │
      SyntheticWorld（运行时生成的合成数据）
```

## 2. 安装与启用

前提是 Claude Code CLI 本身可用并已认证：

```bash
claude --version
# 开发机实测：2.1.280 (Claude Code)

# 如尚未登录，先在交互终端按 Claude Code 正常流程登录 / 配置模型
claude
```

然后在本仓库根目录：

```bash
# 单次提问，返回完整 JSON（含 card、steps、guardrails）
python -m opscopilot ask "通知推送为什么重复？" --agent claude --json

# 启动本地飞书会话预演，由真实 Claude Code 推理
python -m opscopilot web --agent claude

# 或写进 .env 后，所有命令默认使用 Claude
# OPSCOPILOT_AGENT=claude
python -m opscopilot web
```

可配置项：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `OPSCOPILOT_AGENT` | `demo` | `demo` / `claude` / `openai`；命令行 `--agent` 优先 |
| `OPSCOPILOT_CLAUDE_BIN` | `claude` | CLI 可执行文件；Windows 上会自动解析 npm 的 `claude.CMD` |
| `OPSCOPILOT_CLAUDE_MODEL` | 不设置 | 不设时沿用 Claude Code 自己的模型配置；设置后追加 `--model` |
| `OPSCOPILOT_CLAUDE_TIMEOUT` | `120` | 单次调查子进程超时秒数，必须大于 0 |

没有新增 pip 依赖：Claude Code CLI 是外部可选运行时，MCP Server 本身只用 Python 标准库实现。

## 3. Claude Code 调用边界

`ClaudeCliAgent.build_command()` 生成的参数（简化展示）：

```text
claude
  --print
  --output-format stream-json --verbose
  --tools ""                              # 禁用全部内置工具
  --strict-mcp-config                     # 只加载本次传入的 MCP
  --mcp-config '{"mcpServers":{"opscopilot":{...}}}'
  --allowedTools mcp__opscopilot__search_logs,mcp__opscopilot__query_readonly,
                 mcp__opscopilot__recent_changes,mcp__opscopilot__get_service_health
  --permission-mode dontAsk
  --setting-sources ""
  --no-session-persistence
  --append-system-prompt "...只通过 mcp__opscopilot__* 取证并输出事故 JSON..."
  [--model <configured-model>]
```

边界说明：

- **内置工具禁用**：`--tools ""` 使 Bash、Read、Write、Edit、Glob、Grep、WebFetch 等不可用，避免模型绕过只读 MCP 去读本机文件或执行命令。
- **不继承其它 MCP**：`--strict-mcp-config` 忽略用户 / 项目配置里的其它 MCP servers；临时配置只有 `opscopilot` 一个。
- **最小允许列表**：`--allowedTools` 仅包含四个 `mcp__opscopilot__*`；`--permission-mode dontAsk` 不自动批准其它工具；从不使用 `--dangerously-skip-permissions`。
- **不加载项目设置**：`--setting-sources ""`，避免本机 hooks、slash commands、项目指令改变本次调查行为。
- **不留会话**：`--no-session-persistence`；多轮上下文由 OpsCopilot 自己保存脱敏摘要并拼入下一次 stdin prompt。
- **Prompt 走 stdin**：当前问题、历史摘要只在子进程标准输入中，不出现在进程参数或日志中。
- **MCP 启动配置**：`command` 是当前运行的 `sys.executable`，`args=["-m","opscopilot.mcp_server"]`，通过环境变量 `OPSCOPILOT_WORLD_NOW` 让子进程使用与父进程一致的合成时钟，通过 `OPSCOPILOT_DB_DIR` 指定可写临时目录。

Claude 的认证由 Claude Code 自己处理。OpsCopilot 不读取 `~/.claude` 里的令牌，也不会将认证信息写入卡片或审计。

## 4. MCP Server 协议与安全

`opscopilot/mcp_server.py` 的传输是 **stdio + 换行分隔 JSON-RPC 2.0**。stdout 专用于协议消息，没有 print 调试或工具日志污染。

支持：

| JSON-RPC 方法 | 行为 |
|---|---|
| `initialize` | 协商 `2025-06-18` / `2025-03-26` / `2024-11-05`，声明 `tools.listChanged=false`，返回服务名与版本 |
| `notifications/initialized`、`notifications/*` | 通知不回复 |
| `ping` | 返回空结果 |
| `tools/list` | 返回四个工具的名称、描述、`inputSchema` 与 `readOnlyHint/destructiveHint/idempotentHint/openWorldHint` annotations |
| `tools/call` | 校验名称与参数，调用 `ToolRegistry.execute`；返回 MCP `content:[{type:"text",...}]` 与 `isError` |

错误语义：解析失败 `-32700`，非法请求 `-32600`，未知方法 `-32601`，工具调用参数结构错误 `-32602`；工具业务失败（例如 SQL 写入尝试）通过 `isError:true` 的 `ToolResult` 返回给模型，让它可以纠正而不是让整个客户端崩溃。

MCP 并不是绕过护栏的后门：

- `mcp_server.build_tools(world)` 构造的就是公开版正常使用的 `ToolRegistry` 与四个只读工具。
- `search_logs` 里的伪密码 / 伪令牌在 MCP Server 出口已经替换为 `[REDACTED:...]`，模型的 tool message 只有脱敏后的 `ToolResult.model_content()`。
- `query_readonly` 仍经过词法校验、SQLite authorizer、`mode=ro` + `query_only`、行数 / 参数 / 超时限制。通过 MCP 发 `DELETE FROM payments` 仍然失败。
- MCP 进程只持有运行时生成的临时合成 SQLite，不接触真实数据库或任何本机文件工具。

也可以脱离 Claude 单独作为 MCP stdio 服务使用（供其它 MCP 客户端）：

```bash
python -m opscopilot.mcp_server --db-dir .opscopilot-runtime/mcp
# 或安装后使用 console script:
opscopilot-mcp
```

## 5. stream-json 如何变回卡片与轨迹

`parse_claude_stream()` 逐行解析 Claude Code 的事件流，不假设最终只有文本：

- `type=system`：记录 session 元信息；
- `type=assistant`：提取 `message.content[].type=tool_use` 的 id、MCP 名称、入参；
- `type=user`：提取 `tool_result` 的 `tool_use_id`、`is_error`、文本内容；
- `type=result`：取最终 `result`、`is_error`、`subtype`、轮次、耗时与费用元数据。

工具名 `mcp__opscopilot__search_logs` 映射回 `search_logs`，与其它后端共用同一套标题。工具返回的 JSON `summary`、错误、脱敏计数还原成 `TraceStep`；随后模型最终文本先经 `Redactor`，再解析为 `IncidentCard`。若模型返回自由文本，进入与 OpenAI 后端相同的 Markdown 降级卡。

`CopilotService` 仍会做最终卡片级脱敏、记录逐工具审计、保存脱敏会话摘要并渲染飞书 / Web 卡片。也就是说三种后端最终都必须通过同一组出口策略。

限制：

- 当前 CLI 调用是同步的，一次调查结束后才把卡片与轨迹交给界面；不会把 Claude token 逐字流式推到浏览器。
- Claude Code 的 stream-json 没有为每个工具调用提供独立时延，因此轨迹里单步显示 `0 ms`；整次调查耗时由服务层真实测量。
- 模型是否稳定遵守 JSON 输出要求取决于其能力；失败时有降级，不代表可以省略输出验证。

## 6. 验证状态与排障

### 自动测试

`tests/test_mcp_server.py`：

- 协议握手、版本协商、tools/list annotations、工具调用、只读 SQL 攻击拒绝、JSON-RPC 错误；
- 真正的 `python -m opscopilot.mcp_server` 子进程 stdin/stdout 往返。

`tests/test_claude_cli_agent.py`：

- 检查实际构造的命令行只允许四个 MCP 工具并禁用内置工具；
- 以假 Claude 进程返回真实格式的 `stream-json`，验证工具轨迹提取、最终卡片、二次脱敏、历史 prompt、错误步骤与各类失败降级。测试不会消耗 Claude 配额或要求登录。

### 开发机真实冒烟结果（诚实记录）

在 Windows、Python 3.12、Claude Code **2.1.280** 上真实启动 Headless 进程：

```text
INIT tools = [
  mcp__opscopilot__get_service_health,
  mcp__opscopilot__query_readonly,
  mcp__opscopilot__recent_changes,
  mcp__opscopilot__search_logs
]
INIT mcp_servers = [{ name: opscopilot, status: connected }]
ASSISTANT_TEXT = Not logged in · Please run /login
```

这说明 **CLI 参数被真实 Claude Code 接受、MCP Server 成功连接、内置工具确实为空且只发现四个只读 MCP 工具**。但当时非交互进程没有可用登录态，真实模型未进入工具调用，因此**没有伪造“真实模型已产出卡片”的验收结论**。完成 Claude Code 登录后，用 `python -m opscopilot ask ... --agent claude --json` 即可做完整线上验收。

### 常见问题

| 现象 | 原因与处理 |
|---|---|
| 降级卡提示“当前未登录” | 本机 `claude` 在非交互环境没有登录态；先在终端完成 `claude` 登录 / 认证，确保运行 OpsCopilot 的同一环境能调用模型 |
| 提示“未找到 Claude Code CLI” | 未安装或 PATH 不含 `claude`；设置 `OPSCOPILOT_CLAUDE_BIN` 指向可执行文件 |
| 提示超时 | 模型 / MCP 启动较慢或网络不通；检查 `claude` 本身可用性，必要时增加 `OPSCOPILOT_CLAUDE_TIMEOUT` |
| Windows 上直接调用报找不到 `claude` | 代码会用 `shutil.which` 解析 `.CMD` 可执行包装；若仍失败，把 `OPSCOPILOT_CLAUDE_BIN` 设为实际 `claude.CMD` 或 `claude.exe` 完整路径 |
| 在受限沙箱中看到 MCP `uv_spawn EPERM` | 这是操作系统 / 沙箱阻止 Claude 的 Node 子进程创建本地 MCP 子进程，不是 MCP 协议错误；在正常用户环境或允许子进程的沙箱外运行 |
| 真实模型返回自由文本 | 卡片自动降级并保留原始脱敏结论；可换更擅长工具调用与 JSON 指令的模型，或检查 `OPSCOPILOT_CLAUDE_MODEL` |
