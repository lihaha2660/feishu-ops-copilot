from __future__ import annotations

import json
import unittest

from opscopilot.agents import DemoAgent
from opscopilot.cards import FeishuCardRenderer, render_markdown
from opscopilot.models import Evidence, IncidentCard, Severity, TimelineEvent

from tests.helpers import make_tools, make_world


class CardRendererTests(unittest.TestCase):
    def test_colors_and_required_structure(self) -> None:
        renderer = FeishuCardRenderer()
        for severity, color in [
            (Severity.CRITICAL, "red"),
            (Severity.WARNING, "orange"),
            (Severity.INFO, "blue"),
            (Severity.SUCCESS, "green"),
        ]:
            card = IncidentCard(
                title="测试结论",
                severity=severity,
                confidence=87,
                summary="摘要",
                root_cause="根因",
                impact="影响",
                evidence=[Evidence("来源", "标签", "细节")],
                timeline=[TimelineEvent("08:00 UTC", "发布", "详情")],
                next_actions=["行动一", "行动二"],
                caveats=["合成数据"],
                service="svc",
                mode="test",
                duration_ms=12,
                tool_calls=2,
            )
            payload = renderer.render(card)
            self.assertEqual(payload["header"]["template"], color)
            self.assertEqual(payload["header"]["title"]["content"], "测试结论")
            self.assertTrue(payload["config"]["wide_screen_mode"])
            serialized = json.dumps(payload, ensure_ascii=False)
            for text in ("87%", "根因", "影响", "[来源]", "行动一", "合成数据", "test", "12 ms"):
                self.assertIn(text, serialized)
            elements = payload["elements"]
            tags = [item["tag"] for item in elements]
            self.assertIn("hr", tags)
            self.assertIn("note", tags)
            self.assertGreaterEqual(tags.count("div"), 5)

    def test_long_content_is_bounded(self) -> None:
        card = IncidentCard(
            title="标题" * 200,
            severity=Severity.INFO,
            confidence=150,
            summary="很长" * 2000,
            root_cause="根因" * 2000,
            impact="影响" * 2000,
            evidence=[Evidence("源" * 100, "标" * 200, "证" * 2000)] * 20,
            next_actions=["行动" * 500] * 20,
            caveats=["提示" * 1000],
        )
        payload = FeishuCardRenderer().render(card)
        self.assertLessEqual(len(payload["header"]["title"]["content"]), 120)
        self.assertEqual(card.confidence, 100)
        raw = json.dumps(payload, ensure_ascii=False)
        self.assertLess(len(raw), 20000)
        for element in payload["elements"]:
            if "text" in element:
                self.assertLessEqual(len(element["text"]["content"]), 3001)
            if element["tag"] == "note":
                self.assertLessEqual(len(element["elements"][0]["content"]), 1000)
        markdown = render_markdown(card)
        self.assertIn("🔵", markdown)
        self.assertIn("标题标题", markdown)
        self.assertIn("建议的下一步", markdown)

    def test_demo_verdict_renders_to_markdown_and_feishu_payload(self) -> None:
        world = make_world()
        try:
            tools = make_tools(world)
            outcome = DemoAgent(world).investigate("通知推送为什么重复？", tools)
            outcome.card.duration_ms = 33
            outcome.card.tool_calls = len(outcome.steps)
            markdown = render_markdown(outcome.card)
            self.assertIn("重复推送风暴", markdown)
            self.assertIn("RATE_LIMITED", markdown)
            self.assertIn("关键证据", markdown)
            payload = FeishuCardRenderer().render(outcome.card)
            self.assertEqual(payload["header"]["template"], "orange")
            raw = json.dumps(payload, ensure_ascii=False)
            self.assertIn("idempotency_ttl_ms=5000", raw)
            self.assertNotIn("DemoOnly!2026", raw)
        finally:
            world.close()
