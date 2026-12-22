from __future__ import annotations

import json
import unittest

from opscopilot.agents import DemoAgent
from opscopilot.models import Severity

from tests.helpers import make_tools, make_world


class DemoAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.world = make_world()
        cls.tools = make_tools(cls.world)
        cls.agent = DemoAgent(cls.world)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.world.close()

    def test_payment_incident_correlates_four_evidence_sources(self) -> None:
        outcome = self.agent.investigate("支付回调为什么超时？看看是不是刚发布的版本导致的", self.tools)
        card = outcome.card
        self.assertEqual(card.severity, Severity.CRITICAL)
        self.assertEqual(card.confidence, 94)
        self.assertEqual(card.service, "payment-worker")
        self.assertIn("75.7%", card.summary)
        self.assertIn("31", card.summary)
        self.assertIn("v2.8.1", card.title)
        self.assertEqual([step.tool for step in outcome.steps], ["get_service_health", "search_logs", "recent_changes", "query_readonly"])
        self.assertTrue(all(step.status == "ok" for step in outcome.steps))
        self.assertEqual(outcome.redactions, 3)
        self.assertEqual(outcome.context, {"scenario": "payment_incident", "service": "payment-worker"})
        sources = [item.source for item in card.evidence]
        self.assertEqual(sources, ["健康快照", "运行日志", "发布记录", "只读 SQL"])
        serialized = json.dumps(card.to_dict(), ensure_ascii=False)
        self.assertIn("106", serialized)
        self.assertIn("2500 -> 900", serialized)
        self.assertNotIn("DemoOnly!2026", serialized)
        self.assertNotIn("demo-pass-9f3k", serialized)
        self.assertGreaterEqual(len(card.next_actions), 3)
        self.assertTrue(card.caveats)

    def test_notification_incident_quantifies_duplicates(self) -> None:
        outcome = self.agent.investigate("通知推送为什么重复？帮我看下最近半小时的情况", self.tools)
        card = outcome.card
        self.assertEqual(card.severity, Severity.WARNING)
        self.assertEqual(card.confidence, 92)
        self.assertEqual(card.service, "notification-worker")
        self.assertIn("21.9%", card.summary)
        self.assertIn("78", card.summary)
        self.assertIn("14", card.summary)
        self.assertIn("v1.9.2", card.title)
        self.assertEqual(len(outcome.steps), 5)
        self.assertEqual(outcome.steps[2].tool, "search_logs")
        self.assertEqual(outcome.steps[2].row_count, 14)
        self.assertTrue(all(step.status == "ok" for step in outcome.steps))
        self.assertEqual(outcome.steps[-1].row_count, 2)
        details = " ".join(item.detail for item in card.evidence)
        self.assertIn("idempotency_ttl_ms=5000", details)
        self.assertIn("RATE_LIMITED", details)

    def test_overview_and_fallback(self) -> None:
        overview = self.agent.investigate("现在整体服务健康吗？帮我做个值班巡检", self.tools)
        self.assertEqual(overview.card.severity, Severity.WARNING)
        self.assertIn("4 个服务中有 3 个需关注", overview.card.title)
        self.assertEqual(len(overview.card.evidence), 4)
        self.assertEqual(len(overview.steps), 1)
        fallback = self.agent.investigate("帮我写一首关于秋天的诗", self.tools)
        self.assertEqual(fallback.card.severity, Severity.INFO)
        self.assertEqual(fallback.card.confidence, 35)
        self.assertIn("暂未匹配", fallback.card.title)
        self.assertEqual(fallback.context["scenario"], "fallback")
        self.assertIn("openai", " ".join(fallback.card.next_actions).lower())

    def test_follow_up_uses_session_context_only_when_appropriate(self) -> None:
        follow = self.agent.investigate("那要回滚吗？", self.tools, context={"scenario": "payment_incident"})
        self.assertEqual(follow.card.service, "payment-worker")
        self.assertIn("回滚", " ".join(follow.card.next_actions))
        notify_follow = self.agent.investigate("那下一步先做什么？", self.tools, context={"scenario": "notification_incident"})
        self.assertEqual(notify_follow.card.service, "notification-worker")
        no_context = self.agent.investigate("那要回滚吗？", self.tools, context={})
        self.assertEqual(no_context.context["scenario"], "fallback")

    def test_tool_failure_degrades_instead_of_guessing(self) -> None:
        class BrokenLogs:
            def __init__(self, inner):
                self.inner = inner
                self.redactor = inner.redactor

            def get(self, name):
                return self.inner.get(name)

            def execute(self, name, arguments=None):
                if name == "search_logs":
                    from opscopilot.models import ToolResult

                    return ToolResult(ok=False, error="模拟工具故障", summary="工具执行失败，未能取得该维度证据。", tool=name)
                return self.inner.execute(name, arguments)

        outcome = self.agent.investigate("支付回调为什么超时", BrokenLogs(self.tools))  # type: ignore[arg-type]
        self.assertEqual(outcome.card.title, "证据采集未完成，暂不下结论")
        self.assertEqual(outcome.card.confidence, 0)
        self.assertEqual(outcome.card.severity, Severity.WARNING)
        self.assertEqual(len(outcome.card.evidence), 1)
