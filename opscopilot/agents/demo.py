"""Deterministic offline investigator used by the built-in demo.

It is intentionally a small playbook engine, not an LLM. It exercises the same
tool registry and produces the same structured card as the online agent, so the
project can be demonstrated, tested and evaluated without any API credentials.
"""

from __future__ import annotations

import re
from typing import Any

from ..models import AgentOutcome, Evidence, IncidentCard, Severity, TimelineEvent, to_iso
from ..tools.base import ToolRegistry
from ..world import SyntheticWorld
from .base import Agent

_FOLLOW_UP = re.compile(r"(回滚|怎么办|下一步|为什么|继续|影响|建议|怎么处理|恢复|先做|需要|那要|这个|原因|严重吗|会不会)")


class DemoAgent(Agent):
    name = "demo-playbook"
    label = "离线演示引擎"
    description = "Deterministic scenario planner over synthetic data. No network or API key required."

    def __init__(self, world: SyntheticWorld) -> None:
        self.world = world

    # --------------------------------------------------------------- helpers
    def _call(
        self,
        tools: ToolRegistry,
        steps: list[Any],
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        from ..models import TraceStep

        result = tools.execute(name, arguments)
        try:
            title = tools.get(name).title
        except Exception:
            title = name
        steps.append(
            TraceStep(
                step=len(steps) + 1,
                tool=name,
                title=title,
                arguments=result.arguments,
                status="ok" if result.ok else "error",
                summary=result.summary,
                duration_ms=result.duration_ms,
                row_count=result.row_count,
                redactions=result.redactions,
            )
        )
        return result

    def _finish(
        self,
        card: IncidentCard,
        steps: list[Any],
        *,
        scenario: str,
        service: str,
    ) -> AgentOutcome:
        return AgentOutcome(
            card=card,
            steps=steps,
            redactions=sum(step.redactions for step in steps),
            context={"scenario": scenario, "service": service},
            notes=["synthetic-world", "offline"],
        )

    @staticmethod
    def _metric(snapshot: dict[str, Any], key: str) -> dict[str, Any]:
        for item in snapshot.get("metrics", []):
            if item.get("key") == key:
                return item
        return {}

    def _clock(self, minutes_ago: float) -> str:
        return self.world.at(minutes_ago).strftime("%H:%M UTC")

    def _tool_failure(self, steps: list[Any], scenario: str) -> AgentOutcome | None:
        for step in steps:
            if step.status != "ok":
                card = IncidentCard(
                    title="证据采集未完成，暂不下结论",
                    severity=Severity.WARNING,
                    confidence=0,
                    summary="某个只读工具未能返回结果，演示引擎选择降级而不是猜测。",
                    root_cause="工具调用失败，根因尚未定位。",
                    impact="本次未产出根因判断。",
                    evidence=[Evidence("工具轨迹", step.title, step.summary)],
                    next_actions=["检查工具参数或演示数据后重试。"],
                    caveats=["离线演示不会访问真实生产环境。"],
                    mode=self.name,
                )
                return self._finish(card, steps, scenario=scenario, service="")
        return None

    # -------------------------------------------------------------- dispatch
    def investigate(
        self,
        question: str,
        tools: ToolRegistry,
        *,
        history: list[dict[str, str]] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AgentOutcome:
        text = question.casefold()
        previous = (context or {}).get("scenario", "")
        if any(word in text for word in ("通知", "推送", "重复", "notification", "push")):
            return self._notification_incident(tools)
        if any(word in text for word in ("支付", "回调", "payment", "gateway_timeout", "扣款")):
            return self._payment_incident(tools)
        if any(word in text for word in ("巡检", "健康", "整体", "哪些服务", "概况", "status", "health", "overview", "系统怎么样")):
            return self._overview(tools)
        if previous == "notification_incident" and _FOLLOW_UP.search(text):
            return self._notification_incident(tools)
        if previous == "payment_incident" and _FOLLOW_UP.search(text):
            return self._payment_incident(tools)
        return self._fallback(tools, question)

    # -------------------------------------------------------------- payment
    def _payment_incident(self, tools: ToolRegistry) -> AgentOutcome:
        steps: list[Any] = []
        health = self._call(tools, steps, "get_service_health", {"service": "payment-worker"}).data["services"][0]
        logs = self._call(tools, steps, "search_logs", {"service": "payment-worker", "window_minutes": 30, "limit": 8})
        changes = self._call(
            tools, steps, "recent_changes", {"service": "payment-worker", "window_hours": 24, "limit": 3}
        )
        sql = (
            "SELECT status, error_code, COUNT(*) AS count, ROUND(AVG(latency_ms), 1) AS avg_latency_ms "
            "FROM payments WHERE created_at >= ? GROUP BY status, error_code ORDER BY count DESC"
        )
        rows = self._call(
            tools, steps, "query_readonly", {"sql": sql, "params": [to_iso(self.world.at(30))]}
        )
        failed = self._tool_failure(steps, "payment_incident")
        if failed:
            return failed

        success = self._metric(health, "success_rate")
        latency = self._metric(health, "p95_latency_ms")
        log_data = logs.data
        level_counts = log_data.get("levels", {})
        top_code = (log_data.get("top_error_codes") or [{}])[0]
        releases = changes.data.get("releases", [])
        release = releases[0] if releases else {"version": "未知版本", "minutes_ago": 0, "changes": [], "title": ""}
        change_text = "；".join(release.get("changes", [])[:2])
        data_rows = rows.data.get("rows", [])
        total_payments = sum(int(row["count"]) for row in data_rows)
        succeeded = sum(int(row["count"]) for row in data_rows if row["status"] == "succeeded")
        timed_out = [row for row in data_rows if row.get("error_code") == "GATEWAY_TIMEOUT"]
        timeout_total = sum(int(row["count"]) for row in timed_out)
        failed_count = sum(int(row["count"]) for row in timed_out if row["status"] == "failed")
        pending_count = sum(int(row["count"]) for row in timed_out if row["status"] == "pending")
        age = round(float(release.get("minutes_ago", 0)))

        card = IncidentCard(
            title="支付回调超时：v2.8.1 收紧重试预算",
            severity=Severity.CRITICAL,
            confidence=94,
            service="payment-worker",
            summary=(
                f"过去 30 分钟 payment-worker 回调成功率降至 {success.get('value')}%（基线 {success.get('baseline')}%），"
                f"ERROR 共 {level_counts.get('ERROR', 0)} 条且集中在 {top_code.get('code', 'GATEWAY_TIMEOUT')}。"
                f"异常时序与约 {age} 分钟前的 {release.get('version')} 发布高度吻合。"
            ),
            root_cause=(
                f"{release.get('version')} 的发布变更显示 {change_text}。调用方在 900ms 即主动超时，"
                "而网关延迟在发布后抬升，重试预算又只允许 1 次尝试，于是大量回调落入 GATEWAY_TIMEOUT。"
                "这是基于时间相关性与配置值吻合的候选根因，建议用灰度回滚确认因果。"
            ),
            impact=(
                f"窗口内 {total_payments} 笔回调中 {succeeded} 笔成功；{timeout_total} 笔进入超时分支"
                f"（失败 {failed_count}、待处理 {pending_count}）。P95 耗时 {latency.get('value')}ms，"
                f"远高于基线 {latency.get('baseline')}ms。"
            ),
            evidence=[
                Evidence(
                    "健康快照",
                    "成功率与 P95",
                    f"回调成功率 {success.get('value')}%（基线 {success.get('baseline')}%）；"
                    f"P95 {latency.get('value')}ms（基线 {latency.get('baseline')}ms）；状态 critical。",
                ),
                Evidence(
                    "运行日志",
                    f"{level_counts.get('ERROR', 0)} 条 ERROR",
                    f"错误码 TOP1 为 {top_code.get('code', 'GATEWAY_TIMEOUT')}（{top_code.get('count', 0)} 次）；"
                    "样例显示 timeout_ms=900、attempt=1。日志中的伪凭据已由工具层脱敏。",
                ),
                Evidence(
                    "发布记录",
                    f"{release.get('version')} · 约 {age} 分钟前",
                    f"{release.get('title')}：{change_text}。",
                ),
                Evidence(
                    "只读 SQL",
                    f"{total_payments} 笔回调聚合",
                    f"成功 {succeeded}；GATEWAY_TIMEOUT 失败 {failed_count}、待处理 {pending_count}；"
                    "超时样本平均耗时约 954–965ms，贴近 900ms 的本地超时阈值。",
                ),
            ],
            timeline=[
                TimelineEvent(self._clock(age), f"发布 {release.get('version')}", release.get("title", "")),
                TimelineEvent(self._clock(23.5), "开始出现 GATEWAY_TIMEOUT", "随后 ERROR 持续累积，重试未能吸收超时。"),
                TimelineEvent(self._clock(0), "当前影响", f"成功率 {success.get('value')}%，P95 {latency.get('value')}ms。"),
            ],
            next_actions=[
                f"优先回滚 payment-worker 至 v2.8.0；若暂不回滚，评估将 callback_timeout_ms 恢复到 ≥2500ms、重试次数恢复为 3，并确认上游支持幂等。",
                "灰度期间持续观察回调成功率、GATEWAY_TIMEOUT 数量与 P95，验收基线为 99.2% / 620ms。",
                "按同一幂等键核对并安全重放窗口内的 pending 回调，避免漏单或重复扣款。",
                "复盘发布门禁：超时与重试预算变更应配套依赖延迟压测和灰度观察。",
            ],
            caveats=[
                "离线演示使用合成日志、指标与 SQLite 数据；真实环境执行回滚前须由值班负责人确认变更流程。",
                "根因判断来自证据相关性与配置阈值吻合，仍需通过回滚或灰度验证因果关系。",
            ],
            mode=self.name,
        )
        return self._finish(card, steps, scenario="payment_incident", service="payment-worker")

    # ----------------------------------------------------------- notification
    def _notification_incident(self, tools: ToolRegistry) -> AgentOutcome:
        steps: list[Any] = []
        health = self._call(tools, steps, "get_service_health", {"service": "notification-worker"}).data["services"][0]
        logs = self._call(tools, steps, "search_logs", {"service": "notification-worker", "window_minutes": 30, "limit": 4})
        duplicate_logs = self._call(
            tools,
            steps,
            "search_logs",
            {"service": "notification-worker", "keyword": "Duplicate notification", "limit": 3},
        )
        changes = self._call(
            tools, steps, "recent_changes", {"service": "notification-worker", "window_hours": 24, "limit": 3}
        )
        sql = (
            "SELECT status, provider_code, COUNT(*) AS attempts, COUNT(DISTINCT event_id) AS distinct_events "
            "FROM notifications GROUP BY status, provider_code ORDER BY attempts DESC"
        )
        rows = self._call(tools, steps, "query_readonly", {"sql": sql})
        failed = self._tool_failure(steps, "notification_incident")
        if failed:
            return failed

        delivery = self._metric(health, "delivery_success_rate")
        duplicate = self._metric(health, "duplicate_event_rate")
        latency = self._metric(health, "p95_latency_ms")
        levels = logs.data.get("levels", {})
        releases = changes.data.get("releases", [])
        release = releases[0] if releases else {"version": "未知版本", "minutes_ago": 0, "changes": [], "title": ""}
        age = round(float(release.get("minutes_ago", 0)))
        data_rows = rows.data.get("rows", [])
        delivered = next((row for row in data_rows if row["status"] == "delivered"), {})
        limited = next((row for row in data_rows if row["provider_code"] == "RATE_LIMITED"), {})
        delivered_attempts = int(delivered.get("attempts", 0))
        delivered_events = int(delivered.get("distinct_events", 0))
        duplicates = max(0, delivered_attempts - delivered_events)
        change_text = "；".join(release.get("changes", [])[:2])

        card = IncidentCard(
            title="重复推送风暴：v1.9.2 把幂等窗口缩到 5 秒",
            severity=Severity.WARNING,
            confidence=92,
            service="notification-worker",
            summary=(
                f"过去 30 分钟 notification-worker 的事件重复率达到 {duplicate.get('value')}%（基线 {duplicate.get('baseline')}%），"
                f"{delivered_events} 个已投递事件产生了 {delivered_attempts} 次投递，其中 {duplicates} 次是重复。"
                f"日志还出现 {int(limited.get('attempts', 0))} 次 RATE_LIMITED；异常与约 {age} 分钟前的 {release.get('version')} 发布吻合。"
            ),
            root_cause=(
                f"{release.get('version')} 将 {change_text}。5 秒的幂等窗口远短于上游重试周期，"
                "并发从 2 提到 6 又放大了重试风暴，使同一事件被再次渲染并投递，随后触发推送通道限流。"
                "高置信度候选根因；需通过回滚或恢复配置验证。"
            ),
            impact=(
                f"投递成功率 {delivery.get('value')}%（基线 {delivery.get('baseline')}%），P95 投递耗时 {latency.get('value')}ms"
                f"（基线 {latency.get('baseline')}ms）；{duplicates} 次重复投递影响 {duplicates}/{delivered_events}="
                f"{duplicate.get('value')}% 的事件，另有 {int(limited.get('attempts', 0))} 次提供方限流失败。"
            ),
            evidence=[
                Evidence(
                    "健康快照",
                    "重复率与投递成功率",
                    f"事件重复率 {duplicate.get('value')}%（基线 {duplicate.get('baseline')}%）；"
                    f"投递成功率 {delivery.get('value')}%（基线 {delivery.get('baseline')}%）；状态 degraded。",
                ),
                Evidence(
                    "运行日志",
                    f"{sum(levels.values())} 条窗口日志",
                    f"ERROR {levels.get('ERROR', 0)}、WARN {levels.get('WARN', 0)}、INFO {levels.get('INFO', 0)}；"
                    f"错误码 RATE_LIMITED×{int(limited.get('attempts', 0))}，并有队列积压告警。",
                ),
                Evidence(
                    "定向日志",
                    f"{duplicate_logs.row_count or 0} 条重复投递告警",
                    "Duplicate notification emitted：样例显示 idempotency_ttl_ms=5000，直接印证幂等窗口过短。",
                ),
                Evidence(
                    "发布记录",
                    f"{release.get('version')} · 约 {age} 分钟前",
                    f"{release.get('title')}：{change_text}。",
                ),
                Evidence(
                    "只读 SQL",
                    f"{delivered_attempts} 次成功投递 / {delivered_events} 个事件",
                    f"delivered 记录 {delivered_attempts} 条，但 distinct event_id 仅 {delivered_events} 个，"
                    f"多出的 {duplicates} 条即重复投递；RATE_LIMITED 失败记录 {int(limited.get('attempts', 0))} 条。",
                ),
            ],
            timeline=[
                TimelineEvent(self._clock(age), f"发布 {release.get('version')}", "幂等 TTL 86400s→5s，并发 2→6。"),
                TimelineEvent(self._clock(19.4), "重复投递告警开始集中出现", "随后出现提供方限流与队列深度告警。"),
                TimelineEvent(self._clock(0), "当前影响", f"重复率 {duplicate.get('value')}%，投递成功率 {delivery.get('value')}%。"),
            ],
            next_actions=[
                "优先回滚 notification-worker 至 v1.9.1；若保留新版本，立即恢复 idempotency_ttl_seconds=86400、worker_concurrency=2，并评估指数退避。",
                "回滚后核对 duplicate_event_rate 是否回到基线附近、RATE_LIMITED 是否归零、队列深度是否回落。",
                "对已重复触达的用户评估骚扰影响；对限流失败的事件按稳定幂等键安全补发，避免二次重复。",
                "为幂等窗口与提供方重试周期建立配置约束，并在发布前加入重复率回归测试。",
            ],
            caveats=[
                "离线演示使用合成日志、指标与 SQLite 数据；真实环境执行回滚前须由值班负责人确认变更流程。",
                "根因判断基于发布内容、重复日志与数据库聚合的交叉印证，仍需灰度验证。",
            ],
            mode=self.name,
        )
        return self._finish(card, steps, scenario="notification_incident", service="notification-worker")

    # -------------------------------------------------------------- overview
    def _overview(self, tools: ToolRegistry) -> AgentOutcome:
        steps: list[Any] = []
        result = self._call(tools, steps, "get_service_health", {})
        failed = self._tool_failure(steps, "overview")
        if failed:
            return failed
        services = result.data.get("services", [])
        abnormal = [item for item in services if item["status"] != "healthy"]
        labels = {"critical": "严重异常", "degraded": "降级", "healthy": "健康"}
        evidence = []
        for item in services:
            first = item.get("metrics", [{}])[0]
            evidence.append(
                Evidence(
                    "健康快照",
                    f"{item['service']} · {labels.get(item['status'], item['status'])}",
                    f"{first.get('label', '首要指标')} {first.get('value')}{first.get('unit', '')}（基线 {first.get('baseline')}{first.get('unit', '')}）。",
                )
            )
        card = IncidentCard(
            title=f"值班巡检：{len(services)} 个服务中有 {len(abnormal)} 个需关注",
            severity=Severity.WARNING if abnormal else Severity.SUCCESS,
            confidence=98,
            service="all",
            summary=(
                f"本轮合成环境巡检覆盖 {len(services)} 个服务："
                + "、".join(f"{item['service']} {labels.get(item['status'], item['status'])}" for item in services)
                + "。"
            ),
            root_cause=(
                "当前演示世界里同时存在两组故障：payment-worker 回调超时并向 checkout-api 传导；"
                "notification-worker 重复推送并触发提供方限流。order-api 保持健康。"
            ),
            impact="支付与通知是当前主要风险面；建议先处理严重级别更高的支付回调超时。",
            evidence=evidence,
            timeline=[TimelineEvent(self._clock(0), "健康快照采样", "所有数值均为运行时生成的合成数据。")],
            next_actions=[
                "先问「支付回调为什么超时？看看是不是刚发布的版本导致的」，定位最高优先级异常。",
                "再问「通知推送为什么重复？」，检查幂等窗口与重试风暴。",
                "最后复查 order-api 等健康服务，确认问题没有扩散。",
            ],
            caveats=["这是基于合成数据的离线巡检演示，不连接任何真实监控或日志平台。"],
            mode=self.name,
        )
        return self._finish(card, steps, scenario="overview", service="all")

    # -------------------------------------------------------------- fallback
    def _fallback(self, tools: ToolRegistry, question: str) -> AgentOutcome:
        steps: list[Any] = []
        result = self._call(tools, steps, "get_service_health", {})
        summary = result.summary if result.ok else "健康快照工具暂不可用。"
        card = IncidentCard(
            title="离线演示暂未匹配到这个问题",
            severity=Severity.INFO,
            confidence=35,
            service="all",
            summary="当前使用不调用大模型的确定性演练引擎，只内置了支付回调超时、重复推送和健康巡检三个剧本。",
            root_cause="离线演示规划器按关键词与上一轮上下文路由，不具备开放域推理能力。",
            impact="未执行任何写操作，也未对未知问题给出根因结论。" + summary,
            evidence=[Evidence("工具轨迹", "健康全景", summary)],
            next_actions=[
                "点击左侧示例问题体验完整取证链路。",
                "如需分析任意问题，配置 OPSCOPILOT_AGENT=openai 及兼容的模型端点后重启。",
            ],
            caveats=["当前回答来自离线演示引擎；它不会把未匹配的问题伪装成已定位根因。"],
            mode=self.name,
        )
        return self._finish(card, steps, scenario="fallback", service="all")
