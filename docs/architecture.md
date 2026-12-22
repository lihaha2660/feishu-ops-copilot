# 架构说明

本文回答三个问题：OpsCopilot 由哪些部分组成、一次提问如何穿过这些部分、失败时会发生什么。它描述的是仓库里的飞书原生公开作品集实现，而不是某个公司内部部署。渠道契约与企业微信 / 钉钉的扩展边界另见 [channels.md](channels.md)。

## 1. 设计目标

| 目标 | 设计选择 |
|---|---|
| 飞书群内完成值守闭环 | 长连接接收群消息、解析 @ 提及、复用群聊上下文，最终把飞书交互卡片回复到原消息 |
| 回答必须尽量基于证据 | 推理代理只能通过固定工具取数；结论卡强制包含证据、影响与置信度 |
| 模型不应拥有破坏能力 | 工具集合不存在写操作、shell 或任意网络调用；SQL 在引擎层强制只读 |
| 隐私在进入模型之前就被移除 | ToolRegistry 对每个返回结果递归脱敏，CopilotService 对模型最终输出再脱敏一次 |
| 零凭证也能预演飞书体验 | 内置运行时生成的合成世界；本地 Web 复现同一套飞书会话 / 卡片 / 轨迹，默认不调用外部模型或飞书 |
| 不把离线演示冒充成在线 AI | 默认代理明确标注为确定性演示引擎；未知问题降级并提示如何启用在线模型 |
| 失败要诚实 | 工具失败不猜测、模型失败有降级卡、模型自由文本有结构化降级、工具循环有硬上限 |

**非目标**：本项目不自动执行回滚、不写工单、不提供生产级多租户鉴权、不替代真实监控平台。

## 2. 组件与依赖方向

```mermaid
flowchart TB
    subgraph Entry["入口层"]
        CLI["CLI demo / ask / web / feishu"]
        HTTP["server.py<br/>127.0.0.1 HTTP + 同源静态资源"]
        FS["feishu_bot.py<br/>飞书长连接主入口<br/>ChannelAdapter 参考实现"]
    end
    subgraph App["应用层"]
        SVC["CopilotService"]
        POL["AccessController<br/>AccessPolicy + SlidingWindowLimiter + DailyQuota"]
        IG["InputGuard"]
        SES["SessionStore"]
        AUD["AuditLog"]
    end
    subgraph Brain["推理层"]
        DEMO["DemoAgent<br/>确定性剧本"]
        CLAUDE["ClaudeCliAgent<br/>Headless stream-json"]
        LLM["OpenAICompatibleAgent<br/>工具调用循环"]
    end
    MCP["mcp_server.py<br/>标准 MCP stdio JSON-RPC"]
    subgraph Tools["只读工具层"]
        REG["ToolRegistry + Redactor"]
        LOG["SearchLogsTool"]
        SQLT["ReadonlySqlTool"]
        REL["RecentChangesTool"]
        HEALTH["ServiceHealthTool"]
        SQLG["sql_guard.py"]
    end
    subgraph Data["合成数据层"]
        WORLD["SyntheticWorld<br/>logs / releases / health / temp SQLite"]
    end
    RENDER["FeishuCardRenderer / JSON"]

    CLI --> HTTP
    CLI --> FS
    CLI --> SVC
    HTTP --> SVC
    FS --> SVC
    SVC --> POL
    SVC --> IG
    SVC --> SES
    SVC --> AUD
    SVC --> DEMO
    SVC --> CLAUDE
    SVC --> LLM
    DEMO --> REG
    CLAUDE --> MCP
    MCP --> REG
    LLM --> REG
    REG --> LOG
    REG --> SQLT
    REG --> REL
    REG --> HEALTH
    SQLT --> SQLG
    LOG --> WORLD
    SQLT --> WORLD
    REL --> WORLD
    HEALTH --> WORLD
    SVC --> RENDER
```

所有依赖指向内侧：入口只负责协议转换，安全策略不依赖 Web 或飞书 SDK，代理只看到工具注册表，不知道 SQLite 文件路径或原始日志对象。`SyntheticWorld` 在运行时唯一目录中生成临时 SQLite 文件，并支持通过 `db_dir` 指定普通可写目录，以适配受限 Windows 沙箱。

## 3. 一次请求的生命周期

入口：真实协作走 `FeishuBot._on_message`，本地预演走 `CopilotRequestHandler.do_POST("/api/ask")`；两者最终都进入 `CopilotService.ask()`。飞书入口替换的只是身份来源与输出协议，准入、工具和卡片模型完全相同。

| 阶段 | 代码位置 | 发生的事 | 失败 / 拒绝时 |
|---|---|---|---|
| 1. 请求接收 | `CopilotService.ask` | 生成 `request_id`，安全预览后写 `request_received` | — |
| 2. 长度校验 | `CopilotService` | 非空、≤2000 字符 | `invalid_question`，不进入模型 |
| 3. 访问控制 | `AccessController.authorize` | 会话 + 用户双白名单；滑动窗口按用户限流；每日配额 | `not_allowlisted` / `allowlist_unconfigured` / `rate_limited` / `daily_quota_exceeded` |
| 4. 入口防火墙 | `InputGuard.inspect` | 消除零宽字符后匹配提示注入、系统提示词套取、凭据索取、批量导出 | `blocked_by_input_guard`，0 工具调用 |
| 5. 输入脱敏 | `Redactor.redact` | 用户问题里的凭据 / 邮箱在进入代理与会话前替换 | 不会以原始值进入会话记忆或模型上下文 |
| 6. 历史与上下文 | `SessionStore.get` | 取该会话近期轮次及 `scenario` / `service` 元数据，深拷贝隔离 | 过期 / 不存在按新会话处理 |
| 7. 调查 | `Agent.investigate` | DemoAgent 执行剧本；在线代理与模型进行最多 6 轮工具调用 | `AgentError` → 安全降级卡；工具异常 → 错误类名，不泄露堆栈 |
| 8. 最终净化 | `CopilotService._redact_card` | 对模型生成的每个字段再次脱敏 | 统计额外脱敏数量 |
| 9. 收尾 | `CopilotService` | 写入 `duration_ms` / `tool_calls`；追加脱敏后的会话轮次；逐工具记录审计；产出 `CopilotReply` | — |
| 10. 渲染 | `FeishuCardRenderer` 或 Web 客户端 | 结构化卡片 → 飞书交互卡片回复原消息 / 预演界面证据卡 | — |

`CopilotReply.to_dict()` 的稳定顶层字段：

```json
{
  "ok": true,
  "request_id": "f08f32bbed0a",
  "session_id": "web-...",
  "blocked": false,
  "reason_code": "",
  "message": "",
  "card": {},
  "steps": [],
  "redactions": 3,
  "duration_ms": 8,
  "mode": "demo-playbook",
  "guardrails": {},
  "feishu_card": {}
}
```

被拦截时 `ok=false`、`blocked=true`、`card=null`、`steps=[]`，HTTP 状态仍是 200（这是被服务正确处理的安全结果）；畸形 JSON、超长请求体、非法 session_id 等协议错误使用 400 / 413 / 415。

## 4. 代理与工具契约

### 4.1 工具输出

每个工具实现 `run(arguments) -> ToolOutput(data, summary, row_count)`。`ToolRegistry.execute` 统一负责：

1. 参数与工具名检查；未知工具与校验错误转成 `ok=false` 的 `ToolResult`，不抛出到 HTTP 层。
2. 计时、记录工具名与脱敏后的参数。
3. 对 `data` 递归脱敏，对 `summary` 再脱敏，累计 `redactions`。
4. 未预期异常只暴露异常类型，不把堆栈或文件路径交给模型。

`ToolResult.model_content()` 只序列化 `ok`、`summary`、已脱敏 `data`，失败时增加 `error`。它是模型能看到的工具侧全部信息。

### 4.2 四个只读工具

| 工具 | 输入 | 合成数据输出 | 安全边界 |
|---|---|---|---|
| `get_service_health` | 可选 `service`；省略返回全部 | 每个服务的状态、诊断摘要、指标值与基线 | 纯只读内存快照；未知服务报参数错误 |
| `search_logs` | `service`、可选 `keyword` / `level`、`window_minutes` 1–120、`limit` 1–20 | 匹配总数、级别计数、`error_code` TOP、最新 N 条样例 | 只返回合成日志；整个结果经过脱敏；样例默认最多 8 条。支付日志里故意放置了伪密码 / 伪 Bearer 用于验证脱敏 |
| `recent_changes` | `service`、`window_hours` 1–168、`limit` 1–10 | 发布时间、版本、标题、变更列表、相对分钟数 | 只读发布说明，无执行部署的能力 |
| `query_readonly` | 单条 `sql`、可选位置参数 `params` | 列名、行、截断标记 | 四层 SQL 守卫，详见下一节；最多 50 行 |

工具参数使用 JSON Schema 描述，在线代理直接把该 Schema 作为 Function Calling 的 `tools` 发送。

### 4.3 离线剧本如何组织证据

`DemoAgent` 不是随机返回预置文本。它实际调用注册表并读取返回数据，再从结果中提取数值构造结论：

- **支付回调**：`get_service_health(payment-worker)` → `search_logs(payment-worker, 30m)` → `recent_changes(payment-worker, 24h)` → `query_readonly` 按 `status,error_code,AVG(latency_ms)` 聚合。四个工具都成功才给出根因；任一失败立刻降级为“证据采集未完成”，不继续拼结论。
- **重复推送**：健康快照 → 日志总览 → 定向检索 `Duplicate notification` → 近期发布 → SQL 按 `status,provider_code` 统计投递次数与不同 `event_id` 数。78 次投递 − 64 个事件 = 14 次重复，与定向日志的 14 条互相印证。
- **巡检**：一次读取全部健康快照并按状态生成证据清单。
- **未知问题**：只取健康快照并明确声明离线引擎不具备开放域推理能力。

## 5. SQL 只读守卫的四个层次

`ReadonlySqlTool` 调用 `sql_guard.execute_readonly_query`，对 `SyntheticWorld` 生成的 SQLite 文件执行。

1. **语句形状校验**：去首尾空白；拒绝 NUL；UTF-8 ≤4000 字节；只允许一条语句，仅容许末尾一个分号；必须以 `SELECT` 或 `WITH` 开头；拒绝 `--`、`/* */`；拒绝 `INSERT/UPDATE/DELETE/REPLACE/DROP/ALTER/CREATE/ATTACH/DETACH/PRAGMA/VACUUM/REINDEX/ANALYZE/BEGIN/COMMIT/ROLLBACK/TRIGGER/LOAD_EXTENSION/READFILE/WRITEFILE` 等；拒绝 `sqlite_master/sqlite_schema/sqlite_sequence...` 与 `pragma_*` 表值函数。
2. **SQLite 授权器**：建立连接后先查询真实物理表名；授权回调仅放行 `SQLITE_SELECT/SQLITE_READ/SQLITE_FUNCTION` 等读动作。`SQLITE_READ` 只允许显式表白名单（`payments`、`notifications`）以及非物理表的 CTE 名称；其余真实表一律拒绝。禁止 `load_extension/writefile/readfile/fts3_tokenizer` 等函数。
3. **连接只读**：使用 `file:...?mode=ro` URI 打开，随后 `PRAGMA query_only=ON`。即便授权器出现疏漏，文件句柄也不提供写路径。
4. **资源上限**：只接受至多 32 个位置参数，类型限字符串 / 数字 / null，字符串单项 ≤256；进度处理器在超过 1.5 秒时中止；`fetchmany(max_rows+1)` 判定截断，默认最多返回 50 行。

参数化查询用于支付时间窗过滤；通知聚合查询不使用占位符时不传参数，因为 SQLite 会拒绝多余绑定。错误统一转换为不含文件路径的 `SqlGuardError`，再由工具注册表转成安全的失败结果。

## 6. 脱敏管道

`Redactor` 不调用外部服务，不记录命中原文，只返回脱敏文本与按类别计数的 `Finding(category,count)`。

| 类别 | 例子（均为测试用合成值） | 结果 |
|---|---|---|
| private key block | `-----BEGIN OPENSSH PRIVATE KEY-----...` | `[REDACTED:private-key]` |
| Bearer / JWT | `Bearer eyJ...` | `Bearer [REDACTED:token]` |
| 常见平台密钥 | `sk-...`、`ghp_...`、`github_pat_...`、`glpat-...`、`AKIA...`、`xox...` | `[REDACTED:api-key]` |
| URL 内嵌账密 | `https://user:pass@gateway...` | `https://[REDACTED:credentials]@gateway...` |
| 键值凭据 | `password=...`、`"token":"..."`、`Authorization: ...`、`api_key: ...` | 保留键名，值为 `[REDACTED:credential]` |
| 邮箱 | `alice@example.com`（递归字典中） | `a***@example.com` |
| RFC1918 私网 IPv4 | `10.x.x.x`、`192.168.x.x`、`172.16–31.x.x` | `[REDACTED:private-ip]` |
| 字典敏感键 | `{"password": 123456}` | `[REDACTED:credential]` |

脱敏是幂等的：已有 `[REDACTED:...]` 占位符不会再次计数或破坏。空值、`null`、`expired` 等非敏感值不会触发键值规则。上游 `CopilotService` 对最终卡片的所有字符串字段再运行一次，因为在线模型的自由生成内容不应被信任为“已经干净”。

**限制**：正则脱敏不是完整的 DLP。它不能识别所有自定义令牌格式、编码后的秘密或隐写内容。因此架构上仍坚持：工具不返回真实凭据，模型不持有写权限，高风险数据根本不进入合成世界以外的地方。

## 7. 结论卡数据模型

`IncidentCard` 是后端、飞书渲染、Web 渲染共享的稳定契约：

| 字段 | 说明 |
|---|---|
| `title`, `severity`, `confidence` | 结论标题；`critical/warning/info/success`；0–100 整数 |
| `summary`, `root_cause`, `impact` | 摘要、候选根因与推理边界、量化影响 |
| `evidence[]` | `source` 来源类型、`label` 短标签、`detail` 具体数值与事实 |
| `timeline[]` | `time`、`label`、`detail`，用于对应发布与症状出现顺序 |
| `next_actions[]`, `caveats[]` | 按优先级行动、数据局限与待验证项 |
| `service`, `generated_at`, `mode`, `duration_ms`, `tool_calls` | 可追溯元数据，由服务补齐耗时与调用次数 |

`FeishuCardRenderer` 输出经典交互消息 JSON：`config`、带颜色模板的 `header`、摘要、短字段、分隔线、根因、影响、证据、时间线、可执行建议、灰色 `note` 提示与底部元信息。文本按字段截断，证据最多 8 条，避免超出飞书卡片限制。`render_markdown` 用同一模型输出终端文本。

Web 客户端不直接把模型字符串当作 HTML：所有动态字段先经 `escapeHtml` / `richText`，卡片、轨迹与护栏均由结构化 JSON 构造，并受同源 CSP 约束。

## 8. 在线代理：Claude Code CLI + MCP 与 OpenAI 兼容网关

### 8.1 ClaudeCliAgent 与 MCP Server

`ClaudeCliAgent` 把 Claude Code CLI 作为外部推理运行时，通过 Headless `claude -p --output-format stream-json --verbose` 启动。它与其它后端最大的不同是：Claude 侧的工具调用经过**真实 MCP stdio**，而不是进程内回调。

- **启动配置**：每个子进程的 `--mcp-config` 指向 `{opscopilot: {command: sys.executable, args: ["-m","opscopilot.mcp_server"], env: {PYTHONUTF8, OPSCOPILOT_WORLD_NOW, OPSCOPILOT_DB_DIR}}}`。时钟与父世界一致，SQLite 使用独立临时目录，退出后清理。
- **最小工具面**：`--tools ""` 禁用全部内置工具；`--strict-mcp-config` 忽略其它 MCP；`--allowedTools` 仅列四个 `mcp__opscopilot__*`；`--permission-mode dontAsk`；`--setting-sources ""`；`--no-session-persistence`。从不使用跳过权限的 flag。
- **问题输入**：当前问题、最近六条脱敏历史与上一轮关注服务经 stdin 交给 CLI；模型名、可执行文件、超时由环境配置，仓库无密钥。
- **MCP Server**：`opscopilot/mcp_server.py` 是标准库实现的 JSON-RPC 2.0 NDJSON 服务，响应 `initialize` / `ping` / `tools/list` / `tools/call`，忽略通知。stdout 只写协议。`tools/call` 仍调用同一个 `ToolRegistry.execute`，所以工具输出脱敏、SQL 四层守卫与参数上限均保留；结果作为 `content:[{type:"text",text:ToolResult.model_content()}]` 与 `isError` 返回。
- **事件解析**：`parse_claude_stream` 解析 `system` / `assistant.tool_use` / `user.tool_result` / `result`。工具名取 `mcp__opscopilot__` 后缀映射回注册表标题，入参再脱敏，工具 JSON 的 `summary` / `error` / `redactions` 还原成 `TraceStep`；缺失结果或 `is_error` 标为 error。单工具时延未在事件中提供，轨迹记 0 ms；总耗时由服务测量。
- **结果与失败**：`result.result` 先脱敏再走与 OpenAI 后端相同的 JSON→`IncidentCard` / Markdown 降级解析，脱敏计数一并统计并由服务最终脱敏。非零退出、`is_error`、未登录、超时、找不到 CLI、空结果都转成不含 stderr / stdout 原始内容的 `AgentError`，最终是置信度 0 的降级卡。
- **当前真实验收边界**：单元测试用假 CLI 事件流与真实 MCP 子进程；开发机真实 Claude Code 2.1.280 启动后 MCP `connected` 且工具列表为四个 `mcp__opscopilot__*`，但非交互 CLI 未登录，未完成真实模型出卡。另见 [claude-mcp.md](claude-mcp.md)。

### 8.2 OpenAICompatibleAgent

`OpenAICompatibleAgent` 使用 `urllib.request`，只向配置的 `base_url + /chat/completions` 发 POST：

- 请求体：`model`、`messages`、四个工具的 OpenAI Function Schema、`tool_choice=auto`、`temperature=0.1`。
- `Authorization: Bearer <key>` 只存在出站请求头中，不写入结果或日志。
- 每轮解析 `choices[0].message.tool_calls`，`function.arguments` 必须是 JSON 对象，然后调用 `ToolRegistry.execute`，把已脱敏的 `ToolResult.model_content()` 以 `role=tool` 附回。
- 工具参数不合法时生成一条审计可见的错误步骤，而不是崩溃；模型可据此自我纠正。
- 达到 `max_tool_rounds`（默认 6）仍无最终回答时停止，返回“调查轮次达到上限”的警告卡，保留已执行轨迹。
- 最终内容尝试提取 JSON 对象（兼容 Markdown 围栏与前后解释文本），补齐为 `IncidentCard`；缺失标题或摘要、JSON 损坏、模型只回自由文本时进入 `_markdown_fallback`，置信度 55，提示人工核对轨迹。
- HTTP 非 2xx、超时、网络错误、响应缺少 `choices/message`、空内容都转成不含底层细节的 `AgentError`，由服务生成安全降级卡。

## 9. 会话、配额与审计

- **AccessPolicy**：`allowed_chat_ids` 与 `allowed_user_ids` 必须同时非空且都匹配；任一侧为空时整体清空成拒绝所有，避免半配置意外放行。管理员集合仅作为角色标记，不绕过准入。
- **SlidingWindowLimiter**：按用户记录单调时钟事件队列，淘汰窗口外记录，超限返回需等待秒数；测试注入假时钟。内存实现仅单进程。
- **DailyQuota**：按 UTC 日期 + 用户计数，配额在授权时消耗；被白名单拒绝的请求不消耗额度。
- **SessionStore**：`OrderedDict` LRU 风格，有 TTL（默认 1800 秒）、最多 8 轮、最多 1000 个会话；读写深拷贝并加锁。只存脱敏后的用户问题与助手摘要，不存完整原始工具载荷。
- **AuditLog**：线程安全、有界 `deque`，记录 `request_received`、`access_denied`、`input_guard_blocked`、`investigation_started`、逐次 `tool_call`、`investigation_completed`、`session_reset`。详情先递归脱敏；工具审计只记工具名、状态、摘要、耗时、行数、脱敏计数，不记录原始敏感日志行。默认只存在内存并通过本地 `/api/audit` 暴露最近事件。

## 10. 失败模式与降级策略

| 失败 | 当前行为 | 用户看到什么 |
|---|---|---|
| 未配置 / 不匹配白名单 | fail-closed | “当前会话或账号不在允许范围内…”；不进入调查 |
| 超限流 / 配额 | 拒绝 | 含等待秒数或“今日额度已用完”；不调用模型 |
| 可疑提示注入 / 套密钥 | 入口拦截 | 紫色护栏气泡与 `blocked_by_input_guard`；0 步轨迹 |
| 工具参数不合法 | 工具返回安全错误 | 该步 `error` 徽标，不泄露堆栈；离线剧本整体降级不猜测 |
| 工具内部异常 | 注册表捕获，仅暴露异常类型 | 摘要“工具执行失败，未能取得该维度证据” |
| SQL 被拒绝 / 语法错误 | 转 `ToolInputError` | 只读守卫提示；原数据库不变 |
| 离线问题不在剧本内 | 不冒充大模型 | 低置信度信息卡，说明可用路径 |
| 在线模型不可达 / 配置缺失 | `AgentError` 或启动配置错误 | 配置错误退出码 2；运行中返回降级警告卡 |
| Claude CLI 未登录 / 非零退出 / 超时 | MCP 进程可能已连通，但服务捕获为 `AgentError` | “调查代理暂时不可用”，证据中给出脱敏后的认证 / 超时 / 退出码提示 |
| Claude 尝试调用未启用工具 | 内置工具已禁用，通常不会发生；若事件流出现异常工具，轨迹标 error 并脱敏结果 | 该步显示 error，不赋予任何写能力 |
| 模型自由文本 / JSON 损坏 | Markdown 降级卡 | 原始结论截断、脱敏，并提示核对轨迹 |
| 模型反复调用工具 | 轮数硬上限 | “调查轮次达到上限”，保留证据轨迹 |
| HTTP 畸形请求 | 协议错误码 | 400 / 413 / 415，不返回堆栈 |
| Web 客户端断连 | 服务端忽略 BrokenPipe；前端显示不可用提示 | 可重试，不污染会话 |

## 11. 部署形态与扩展点

**本地演示**：`python -m opscopilot web` 单进程内置 HTTP 服务，静态资源来自包内 `web/`，运行期 SQLite 放在 `.opscopilot-runtime/`（已被 `.gitignore` 忽略）。

**飞书主入口**：`python -m opscopilot feishu` 延迟导入 `lark-oapi`（传输层依赖，仅真实接入时需要安装），构造 Long Connection WebSocket 客户端与事件分发器。`FeishuBot` 实现 `ChannelAdapter`：`parse_inbound` 解析事件并返回 `InboundMessage(channel="feishu")`，`deliver` 把 `CopilotReply` 转成飞书卡片回复。飞书适配层只做协议转换，沿用相同准入、工具、卡片与审计。需要真实应用凭证，当前仓库仅提供适配代码与离线结构测试；企微 / 钉钉的扩展方式见 [channels.md](channels.md)。

**扩展一个新只读工具**：

1. 在 `opscopilot/tools/` 实现 `Tool` 子类，声明 `name/title/description/parameters` 与 `run`，只返回最小必要数据；
2. 在 `runtime.build_runtime` 注册；
3. 在 `DemoAgent` 剧本中按需调用，并给 Web 客户端 `TOOL_META` 增加图标映射；
4. 为该工具的参数校验、失败路径与脱敏结果增加测试。

**上线前至少需要补齐**：共享会话 / 限流 / 审计存储、真实可观测平台只读工具及其凭据隔离、模型输出的评测集、人工审批与变更闭环、可观测性（延迟、工具错误率、脱敏计数）以及组织合规评审。这也是将作品集版与生产系统区分开来的边界。
