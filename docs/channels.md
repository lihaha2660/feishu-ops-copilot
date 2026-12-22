# 渠道策略：飞书做深，企业微信 / 钉钉可插拔

OpsCopilot 的第一身份是**飞书原生值班助手**。企业微信、钉钉等公司通讯工具不是另一个产品，而是同一套“准入 → 只读调查 → 结构化卡片 → 审计”大脑的不同入口。

## 为什么先做飞书

飞书群本身就是值班协作现场：告警、讨论、追问和处置都在同一个会话里。把机器人放在这里，工程师不用切换到另一个 AI 控制台，也不需要把日志 ID 或问题复制出来。

公开版围绕飞书的关键交互设计：

| 飞书能力 | 在 OpsCopilot 中如何使用 | 代码位置 |
|---|---|---|
| 群内 @ 应用机器人 | 用户在原群用自然语言描述异常；解析 `im.message.receive_v1`，去掉 `@_user_n` 提及，只取真实文本 | `feishu_bot.parse_text_event` |
| 长连接事件订阅 | `lark-oapi` WebSocket 客户端接收事件，不需要为接收消息暴露公网回调 URL | `FeishuBot.run` / `FeishuBot._on_message` |
| 企业身份标识 | `chat_id` 走会话白名单，发送者 `open_id` 走用户白名单与配额；两者都必须命中 | `AccessPolicy`、`FeishuBot._on_message` |
| 交互消息卡片 | 结论渲染为带红 / 橙 / 蓝 / 绿标题栏、摘要、证据、时间线、建议与注意事项的飞书卡片，并回复到原消息 | `cards.FeishuCardRenderer`、`FeishuBot.deliver` |
| 群内继续追问 | 以 `feishu-<chat_id>` 作为会话键，TTL 内“那要回滚吗？”复用上一轮服务上下文 | `SessionStore`、`CopilotService.ask` |
| 消息长度与安全降级 | 卡片序列化后接近飞书长度上限时退回纯文本摘要；纯文本回复仍保留入口拦截与最终脱敏 | `FeishuBot.deliver`、`MAX_CARD_CONTENT` |

**当前边界**：飞书适配层代码、文本事件解析、卡片 payload 与回复结构已实现并通过离线测试；真实飞书应用需要自己的 App ID / Secret、机器人权限、事件订阅和测试群，本仓库没有内置真实凭证，也没有声称已经完成线上联调。当前只处理文本消息，不下载图片或附件。Web 界面是无需真实飞书凭证的“飞书会话预演”，不是真实飞书客户端。

## 同一大脑，多个渠道

`opscopilot/channels/base.py` 定义了渠道边界：

```python
@dataclass(frozen=True, slots=True)
class InboundMessage:
    channel: str      # "feishu" | "wecom" | "dingtalk" | ...
    chat_id: str
    user_id: str
    message_id: str
    text: str

@runtime_checkable
class ChannelAdapter(Protocol):
    channel_id: str
    def parse_inbound(self, raw_event: Any) -> InboundMessage | None: ...
    def deliver(self, incoming: InboundMessage, reply: CopilotReply) -> DeliveryResult: ...
```

`FeishuBot` 是 `ChannelAdapter` 的参考实现：`parse_text_event` 返回带 `channel="feishu"` 的 `InboundMessage`，`deliver` 把同一张 `IncidentCard` 转为飞书回复。策略、代理、只读工具、SQL 守卫、脱敏、会话与审计都不依赖飞书 SDK。

## 适配器现状与规划

| 渠道 | 状态 | 接收方式 | 回复形态 | 关键差异 |
|---|---|---|---|---|
| **飞书** | 参考适配器已实现；待真实应用凭证联调 | 长连接事件 `im.message.receive_v1`，可选依赖 `lark-oapi` | 交互消息卡片 JSON；超长时文本摘要 | `chat_id` / `open_id`；回复原 `message_id` |
| **企业微信** | 设计可复用，未实现、未声称已支持 | 通常由自建应用接收企业微信回调（需校验签名、解密消息；或按组织既有网关方式接入） | 通过应用消息 API 发 Markdown / 模板卡片，受企业微信能力与长度限制 | 需要 corp_id / agent 配置与回调 URL 可达；用户身份为成员 `userid`，会话 / 群 ID不同；需处理消息去重与 access token 缓存 |
| **钉钉** | 设计可复用，未实现、未声称已支持 | 优先考虑 Stream 模式（出站长连接，无需公网回调），或机器人回调 | ActionCard / Markdown，或会话临时 Webhook 回复 | 身份字段、会话上下文与卡片 schema 不同；临时 Webhook 有时效，需独立处理 |
| 其他（Slack / Teams…） | 非当前路线 | — | — | 只有在真实需求出现时再抽象，避免为假想渠道过度设计 |

> 本表对企微、钉钉的描述是**接入设计输入**，仓库目前没有它们的实现、依赖或密钥。先把飞书这一条链路做实，再按相同契约接入第二个渠道，比现在同时挂四个半成品适配器更有工程价值。

## 接入企业微信时需要做什么

不需要改 `CopilotService`，只需要新增一个 `WeComBot` 适配器并补测试：

1. **接收与验签解密**：用企业微信官方 SDK 或组织已有的回调网关接收加密事件，校验签名、解密并去重 `MsgId`。不要在适配器里记录明文消息体。
2. **归一化入站消息**：只接受文本 / 语音转文本等受支持类型，构造 `InboundMessage(channel="wecom", chat_id=..., user_id=..., message_id=..., text=...)`。用户 / 群标识建议带渠道前缀，避免与飞书 `open_id` / `chat_id` 命名空间碰撞。
3. **调用同一个服务**：`CopilotService.ask(text, chat_id=..., user_id=..., session_id=...)`。准入仍 fail-closed；企业微信用户和群必须分别加入自己的白名单。
4. **渲染回复**：优先把 `IncidentCard` 映射为 Markdown 或模板卡片；若组织应用没有对应能力或内容超长，退回纯文本摘要。不要绕过 `CopilotService` 的最终脱敏自己拼模型原始输出。
5. **可靠发送**：缓存并刷新企业微信 access token（放 Secret 通道，不进日志），处理网络重试与幂等，避免超时重试造成重复回复。
6. **测试而非猜 API**：用真实企业测试账号验证回调加解密、身份字段、消息长度、限流与卡片展示；仓库默认测试继续保持零第三方依赖，不把未验证的企微协议代码包装成“已完成”。

## 多渠道路线图

1. **先巩固飞书**：可选的卡片进度原地刷新、按钮交互、图片 / 文件解析、真实测试企业验证。
2. **提炼回归套件**：把渠道无关的 `CopilotService` 契约测试固定下来；任何新渠道只新增解析 / 投递两层测试。
3. **第二渠道优先做企业微信**：需求最常见，但回调与身份差异也最大，适合检验抽象是否成立。
4. **最后才考虑平台化**：当至少两个渠道真实运行后，再决定是否抽成统一网关；现在保留清晰边界而不做多租户平台。

飞书是入口，不是限制。把这个入口做深，同时把边界留对，才是可演进的企业通讯工具助手。
