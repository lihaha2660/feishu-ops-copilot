from __future__ import annotations

import json
import unittest
from copy import deepcopy

from opscopilot.agents import AgentError, OpenAICompatibleAgent
from opscopilot.agents.openai_compat import extract_json_object
from opscopilot.models import Severity

from tests.helpers import make_service, make_tools, make_world


def tool_call(name: str, arguments: object, call_id: str = "call_1") -> dict:
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": raw}}]}}]}


def final_answer(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


class FakeTransport:
    def __init__(self, responses: list[object]) -> None:
        self.responses = deepcopy(responses)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": headers, "payload": deepcopy(payload), "timeout": timeout})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


VERDICT = {
    "title": "在线模型归纳：支付回调超时",
    "severity": "critical",
    "confidence": 88,
    "summary": "支付回调错误集中在发布之后，超时预算收紧是主要候选根因。",
    "root_cause": "回调超时预算收紧。联系 ops@example.com，临时 api_key=sk-online1234567890abcdefghijkl。",
    "impact": "成功率 75.7%，基线 99.2%。",
    "service": "payment-worker",
    "evidence": [{"source": "运行日志", "label": "GATEWAY_TIMEOUT", "detail": "31 条 ERROR，样例 timeout_ms=900。"}],
    "timeline": [{"time": "约 41 分钟前", "label": "发布 v2.8.1", "detail": "超时 2500→900ms"}],
    "next_actions": ["先灰度回滚 v2.8.1，再观察成功率。"],
    "caveats": ["数据来自合成演示世界。"],
}


class OpenAICompatibleAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.world = make_world()
        self.tools = make_tools(self.world)

    def tearDown(self) -> None:
        self.world.close()

    def agent(self, transport: FakeTransport, **kwargs) -> OpenAICompatibleAgent:
        return OpenAICompatibleAgent(
            base_url="https://llm.example.invalid/v1/",
            api_key="test-key-never-sent",
            model="demo-tool-model",
            transport=transport,
            **kwargs,
        )

    def test_tool_round_trip_then_structured_verdict_is_redacted(self) -> None:
        transport = FakeTransport([tool_call("search_logs", {"service": "payment-worker", "limit": 4}), final_answer("```json\n" + json.dumps(VERDICT, ensure_ascii=False) + "\n```")])
        agent = self.agent(transport)
        service, _ = make_service(agent=agent, world=self.world)
        # make_service used the same world but created its own tools; swap in our tools.
        service.tools = self.tools
        reply = service.ask("支付回调为什么超时？", chat_id="demo-chat", user_id="demo-user", session_id="online")
        self.assertTrue(reply.ok)
        self.assertFalse(reply.blocked)
        card = reply.card
        self.assertEqual(card.mode, "openai-compatible")
        self.assertEqual(card.title, "在线模型归纳：支付回调超时")
        self.assertEqual(card.severity, Severity.CRITICAL)
        self.assertEqual(card.confidence, 88)
        self.assertEqual(card.tool_calls, 1)
        self.assertEqual(reply.steps[0].tool, "search_logs")
        self.assertEqual(reply.steps[0].redactions, 3)
        self.assertEqual(len(transport.calls), 2)
        first = transport.calls[0]
        self.assertEqual(first["url"], "https://llm.example.invalid/v1/chat/completions")
        self.assertEqual(first["headers"]["Authorization"], "Bearer test-key-never-sent")
        self.assertEqual(first["payload"]["model"], "demo-tool-model")
        self.assertEqual([item["function"]["name"] for item in first["payload"]["tools"]], ["search_logs", "query_readonly", "recent_changes", "get_service_health"])
        self.assertIn("只读", first["payload"]["messages"][0]["content"])
        second = transport.calls[1]
        tool_messages = [message for message in second["payload"]["messages"] if message["role"] == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(tool_messages[0]["tool_call_id"], "call_1")
        self.assertNotIn("DemoOnly!2026", tool_messages[0]["content"])
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", tool_messages[0]["content"])
        self.assertIn("[REDACTED:credential]", tool_messages[0]["content"])
        # Model output passes through the service's final redaction layer too.
        self.assertNotIn("ops@example.com", card.root_cause)
        self.assertIn("o***@example.com", card.root_cause)
        self.assertNotIn("sk-online1234567890abcdefghijkl", card.root_cause)
        self.assertGreaterEqual(reply.redactions, 5)
        self.assertEqual(reply.guardrails["redaction"]["count"], reply.redactions)
        dump = json.dumps(reply.to_dict(), ensure_ascii=False)
        self.assertNotIn("DemoOnly!2026", dump)
        self.assertNotIn("test-key-never-sent", dump)

    def test_plain_markdown_answer_degrades_safely(self) -> None:
        raw_text = "可能是回调超时。联系 ops@example.com，password=VerySecret99。"
        transport = FakeTransport([final_answer(raw_text)])
        agent = self.agent(transport)
        outcome = agent.investigate("随便问问", self.tools)
        self.assertEqual(outcome.card.title, "模型返回了自由文本结论")
        self.assertEqual(outcome.card.confidence, 55)
        self.assertEqual(outcome.steps, [])
        self.assertIn("markdown-fallback", outcome.notes)
        self.assertNotIn("ops@example.com", outcome.card.summary)
        self.assertNotIn("VerySecret99", outcome.card.summary)
        self.assertIn("[REDACTED:credential]", outcome.card.summary)

    def test_round_limit_stops_unbounded_tool_loops(self) -> None:
        shared = tool_call("get_service_health", {"service": "order-api"}, "call_a")
        transport = FakeTransport([deepcopy(shared), deepcopy(shared), deepcopy(shared)])
        agent = self.agent(transport, max_tool_rounds=2)
        outcome = agent.investigate("一直查下去", self.tools)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(outcome.card.title, "调查轮次达到上限")
        self.assertEqual(outcome.card.severity, Severity.WARNING)
        self.assertEqual(outcome.card.confidence, 30)
        self.assertEqual(len(outcome.steps), 2)
        self.assertIn("round-limit", outcome.notes)

    def test_malformed_tool_arguments_become_an_audited_error_step(self) -> None:
        transport = FakeTransport([tool_call("search_logs", "{not-json"), final_answer(json.dumps(VERDICT, ensure_ascii=False))])
        agent = self.agent(transport)
        outcome = agent.investigate("查一下", self.tools)
        self.assertEqual(len(outcome.steps), 1)
        self.assertEqual(outcome.steps[0].status, "error")
        self.assertEqual(outcome.steps[0].tool, "search_logs")
        self.assertEqual(outcome.card.severity, Severity.CRITICAL)
        second = transport.calls[1]["payload"]["messages"]
        self.assertTrue(any(message["role"] == "tool" and "JSON" in message["content"] for message in second))

    def test_transport_errors_raise_sanitized_agent_error(self) -> None:
        agent = self.agent(FakeTransport([OSError("connection refused with internal details")]))
        with self.assertRaises(AgentError) as caught:
            agent.investigate("查一下", self.tools)
        self.assertNotIn("internal details", str(caught.exception))

    def test_missing_choices_or_empty_content_raise_agent_error(self) -> None:
        for bad in ({"choices": []}, {"choices": [{"message": {"role": "assistant", "content": ""}}]}, {}):
            with self.subTest(bad=bad):
                agent = self.agent(FakeTransport([bad]))
                with self.assertRaises(AgentError):
                    agent.investigate("查一下", self.tools)

    def test_constructor_validates_required_configuration(self) -> None:
        with self.assertRaises(ValueError):
            OpenAICompatibleAgent(base_url="", api_key="k", model="m")
        with self.assertRaises(ValueError):
            OpenAICompatibleAgent(base_url="https://x.invalid", api_key="", model="m")
        with self.assertRaises(ValueError):
            OpenAICompatibleAgent(base_url="https://x.invalid", api_key="k", model="")

    def test_extract_json_object_handles_fences_and_prose(self) -> None:
        self.assertEqual(extract_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(extract_json_object('结论如下：{"a": {"b": 2}} 以上'), {"a": {"b": 2}})
        self.assertIsNone(extract_json_object("not json"))
        self.assertIsNone(extract_json_object("[1,2,3]"))
        self.assertIsNone(extract_json_object('{"broken":'))
