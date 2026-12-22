from __future__ import annotations

import json
import subprocess
import sys
import unittest
from copy import deepcopy

from opscopilot.agents import AgentError, ClaudeCliAgent
from opscopilot.agents.claude_cli import CLAUDE_SYSTEM_PROMPT, CliRunResult, parse_claude_stream
from opscopilot.models import Severity, to_iso

from tests.helpers import FIXED_NOW, RUNTIME, make_service, make_tools, make_world
from tests.test_openai_agent import VERDICT

PAYMENT = "支付回调为什么超时？看看是不是刚发布的版本导致的"


def ndjson(events: list[dict | str]) -> str:
    return "\n".join(event if isinstance(event, str) else json.dumps(event, ensure_ascii=False) for event in events) + "\n"


class FakeRunner:
    def __init__(self, *, result: CliRunResult | None = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, command, prompt, timeout, env):
        self.calls.append({"command": list(command), "prompt": prompt, "timeout": timeout, "env": env})
        if self.error is not None:
            raise self.error
        assert self.result is not None
        return self.result


class ClaudeCliAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.world = make_world()
        self.tools = make_tools(self.world)

    def tearDown(self) -> None:
        self.world.close()

    def agent(self, runner: FakeRunner, **kwargs) -> ClaudeCliAgent:
        options = dict(
            executable="claude-test-entry",
            timeout_seconds=33,
            world_now=to_iso(FIXED_NOW),
            world_db_dir=RUNTIME,
            runner=runner,
        )
        options.update(kwargs)
        return ClaudeCliAgent(**options)

    def stream(self, final_result: str | None = None, *, second_calls: bool = True) -> str:
        first = self.tools.execute("search_logs", {"service": "payment-worker", "limit": 4})
        query = "SELECT status, COUNT(*) AS count FROM payments GROUP BY status ORDER BY count DESC"
        second = self.tools.execute("query_readonly", {"sql": query})
        verdict_text = json.dumps(VERDICT, ensure_ascii=False) if final_result is None else final_result
        events: list[dict | str] = [
            "This is a non-JSON diagnostic line that Claude Code can emit.",
            {"type": "system", "subtype": "init", "session_id": "sess_demo", "tools": ["mcp__opscopilot__search_logs"]},
            {
                "type": "assistant",
                "session_id": "sess_demo",
                "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_01", "name": "mcp__opscopilot__search_logs", "input": {"service": "payment-worker", "limit": 4}}]},
            },
            {
                "type": "user",
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_01", "is_error": False, "content": [{"type": "text", "text": first.model_content()}]}]},
            },
        ]
        if second_calls:
            events += [
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_02", "name": "mcp__opscopilot__query_readonly", "input": {"sql": query}}]},
                },
                {
                    "type": "user",
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_02", "is_error": False, "content": second.model_content()}]},
                },
            ]
        events.append(
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "```json\n" + verdict_text + "\n```",
                "session_id": "sess_demo",
                "num_turns": 4,
                "duration_ms": 1234,
                "total_cost_usd": 0.012,
            }
        )
        return ndjson(events)

    def test_command_is_claude_headless_with_only_read_only_mcp_tools(self) -> None:
        runner = FakeRunner(result=CliRunResult(0, ""))
        agent = self.agent(runner, model="claude-demo-model")
        command = agent.build_command(self.tools)
        self.assertEqual(command[0], "claude-test-entry")
        for flag in ("--print", "--strict-mcp-config", "--no-session-persistence", "--verbose"):
            self.assertIn(flag, command)
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertNotIn("--allow-dangerously-skip-permissions", command)

        def value(flag: str) -> str:
            return command[command.index(flag) + 1]

        self.assertEqual(value("--output-format"), "stream-json")
        self.assertEqual(value("--tools"), "")
        self.assertEqual(value("--permission-mode"), "dontAsk")
        self.assertEqual(value("--setting-sources"), "")
        self.assertEqual(value("--model"), "claude-demo-model")
        self.assertIn("只读", value("--append-system-prompt"))
        self.assertIn("JSON", value("--append-system-prompt"))
        allowed = value("--allowedTools").split(",")
        self.assertEqual(
            allowed,
            [
                "mcp__opscopilot__search_logs",
                "mcp__opscopilot__query_readonly",
                "mcp__opscopilot__recent_changes",
                "mcp__opscopilot__get_service_health",
            ],
        )
        self.assertFalse(any(name in {"Bash", "Read", "Write", "Edit", "WebFetch"} for name in allowed))
        config = json.loads(value("--mcp-config"))
        self.assertEqual(list(config["mcpServers"]), ["opscopilot"])
        server = config["mcpServers"]["opscopilot"]
        self.assertEqual(server["command"], sys.executable)
        self.assertEqual(server["args"], ["-m", "opscopilot.mcp_server"])
        self.assertEqual(server["env"]["PYTHONUTF8"], "1")
        self.assertEqual(server["env"]["OPSCOPILOT_WORLD_NOW"], to_iso(FIXED_NOW))
        self.assertEqual(server["env"]["OPSCOPILOT_DB_DIR"], str(RUNTIME.resolve()))
        without_model = self.agent(runner).build_command(self.tools)
        self.assertNotIn("--model", without_model)

    def test_stream_parser_extracts_tools_results_and_final_envelope(self) -> None:
        parsed = parse_claude_stream(self.stream())
        self.assertEqual(parsed.session_id, "sess_demo")
        self.assertEqual([call.name for call in parsed.tool_calls], ["mcp__opscopilot__search_logs", "mcp__opscopilot__query_readonly"])
        self.assertEqual(parsed.tool_calls[0].id, "toolu_01")
        self.assertIn("toolu_01", parsed.tool_results)
        self.assertFalse(parsed.tool_results["toolu_01"].is_error)
        self.assertEqual(parsed.num_turns, 4)
        self.assertEqual(parsed.duration_ms, 1234)
        self.assertEqual(parsed.total_cost_usd, 0.012)
        self.assertFalse(parsed.is_error)
        self.assertEqual(parsed.subtype, "success")
        self.assertIn("在线模型归纳", parsed.final_text)
        failed = parse_claude_stream(ndjson([{"type": "result", "subtype": "error_during_execution", "is_error": True, "result": ""}]))
        self.assertTrue(failed.is_error)
        self.assertEqual(failed.subtype, "error_during_execution")
        self.assertEqual(parse_claude_stream("plain text no events").final_text, "")

    def test_service_end_to_end_with_fake_claude_process_and_history(self) -> None:
        runner = FakeRunner(result=CliRunResult(0, self.stream(), "diagnostic on stderr"))
        agent = self.agent(runner)
        service, _ = make_service(agent=agent, world=self.world)
        service.tools = self.tools
        reply = service.ask(PAYMENT, chat_id="demo-chat", user_id="demo-user", session_id="claude-e2e")
        self.assertTrue(reply.ok)
        self.assertFalse(reply.blocked)
        card = reply.card
        self.assertEqual(card.mode, "claude-cli")
        self.assertEqual(card.title, "在线模型归纳：支付回调超时")
        self.assertEqual(card.severity, Severity.CRITICAL)
        self.assertEqual(card.confidence, 88)
        self.assertEqual(card.tool_calls, 2)
        self.assertEqual([step.tool for step in reply.steps], ["search_logs", "query_readonly"])
        self.assertEqual([step.title for step in reply.steps], ["检索运行日志", "只读 SQL 取证"])
        self.assertEqual([step.status for step in reply.steps], ["ok", "ok"])
        self.assertIn("76 条日志", reply.steps[0].summary)
        self.assertEqual(reply.steps[0].redactions, 3)
        self.assertEqual(reply.steps[0].duration_ms, 0)
        self.assertIn("只读查询成功", reply.steps[1].summary)
        self.assertEqual(reply.mode, "claude-cli")
        self.assertEqual(reply.guardrails["tool_scope"]["status"], "enforced")
        self.assertEqual(reply.guardrails["sql_guard"]["status"], "enforced")
        # First tool redacted 3 fake credentials; final model text was redacted again by the service.
        self.assertGreaterEqual(reply.redactions, 5)
        self.assertNotIn("ops@example.com", card.root_cause)
        self.assertIn("o***@example.com", card.root_cause)
        self.assertNotIn("sk-online1234567890abcdefghijkl", card.root_cause)
        self.assertEqual(len(runner.calls), 1)
        call = runner.calls[0]
        self.assertEqual(call["timeout"], 33.0)
        self.assertIsNone(call["env"])
        self.assertIn(PAYMENT, call["prompt"])
        self.assertNotIn("本会话此前", call["prompt"])
        audit_dump = json.dumps(service.recent_audit(100), ensure_ascii=False)
        self.assertNotIn("DemoOnly!2026", audit_dump)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", audit_dump)

        follow = service.ask("那要回滚吗？", chat_id="demo-chat", user_id="demo-user", session_id="claude-e2e")
        self.assertTrue(follow.ok)
        self.assertEqual(len(runner.calls), 2)
        second_prompt = runner.calls[1]["prompt"]
        self.assertIn("本会话此前的脱敏对话摘要", second_prompt)
        self.assertIn(PAYMENT, second_prompt)
        self.assertIn("那要回滚吗？", second_prompt)
        self.assertIn("在线模型归纳：支付回调超时", second_prompt)
        self.assertEqual(len(service.sessions.get("claude-e2e").turns), 4)

    def test_free_text_final_result_degrades_and_is_redacted(self) -> None:
        raw = "可能是回调超时。联系 ops@example.com，password=VerySecret99。"
        runner = FakeRunner(result=CliRunResult(0, self.stream(raw, second_calls=False)))
        outcome = self.agent(runner).investigate("查一下", self.tools)
        self.assertEqual(outcome.card.title, "模型返回了自由文本结论")
        self.assertEqual(outcome.card.mode, "claude-cli")
        self.assertEqual(len(outcome.steps), 1)
        self.assertEqual(outcome.card.confidence, 55)
        self.assertIn("markdown-fallback", outcome.notes)
        self.assertNotIn("VerySecret99", outcome.card.summary)
        self.assertNotIn("ops@example.com", outcome.card.summary)
        self.assertIn("[REDACTED:credential]", outcome.card.summary)

    def test_failed_or_missing_tool_calls_become_error_steps_without_leaking(self) -> None:
        denied = self.tools.execute("query_readonly", {"sql": "DELETE FROM payments"})
        events = [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "mcp__opscopilot__query_readonly", "input": {"sql": "DELETE FROM payments"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": [{"type": "text", "text": denied.model_content()}]}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t2", "name": "mcp__opscopilot__search_logs", "input": {"service": "payment-worker"}}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "cat .env"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t3", "is_error": True, "content": "permission denied password=TraceSecret77"}]}},
            {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(VERDICT, ensure_ascii=False)},
        ]
        outcome = self.agent(FakeRunner(result=CliRunResult(0, ndjson(events)))).investigate("查一下", self.tools)
        self.assertEqual(len(outcome.steps), 3)
        self.assertEqual([step.status for step in outcome.steps], ["error", "error", "error"])
        self.assertEqual(outcome.steps[0].tool, "query_readonly")
        self.assertEqual(outcome.steps[1].tool, "search_logs")
        self.assertIn("未收到", outcome.steps[1].summary)
        self.assertEqual(outcome.steps[2].tool, "Bash")
        self.assertEqual(outcome.steps[2].title, "Bash")
        self.assertNotIn("TraceSecret77", outcome.steps[2].summary)
        self.assertEqual(outcome.steps[2].redactions, 1)
        self.assertEqual(outcome.redactions, 3)
        self.assertEqual(outcome.card.title, "在线模型归纳：支付回调超时")

    def test_process_errors_are_sanitized_agent_errors(self) -> None:
        cases: list[tuple[FakeRunner, str]] = [
            (FakeRunner(result=CliRunResult(2, "", "stderr password=DoNotLeakThis")), "退出码 2"),
            (FakeRunner(result=CliRunResult(0, ndjson([{"type": "result", "subtype": "error_during_execution", "is_error": True, "result": ""}]))), "error_during_execution"),
            (FakeRunner(result=CliRunResult(1, ndjson([{"type": "result", "subtype": "success", "is_error": True, "result": "Not logged in · Please run /login"}]))), "当前未登录"),
            (FakeRunner(result=CliRunResult(0, "not-json\n", "")), "未返回最终结果"),
            (FakeRunner(error=subprocess.TimeoutExpired(["claude"], 1)), "超时"),
            (FakeRunner(error=FileNotFoundError("claude")), "未找到"),
            (FakeRunner(error=OSError("cannot spawn")), "无法启动"),
        ]
        for runner, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(AgentError) as caught:
                    self.agent(runner).investigate("查一下", self.tools)
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn("DoNotLeakThis", str(caught.exception))

    def test_constructor_requires_executable(self) -> None:
        with self.assertRaises(ValueError):
            ClaudeCliAgent(executable="")
