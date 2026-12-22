"""Optional Claude Code CLI backend using real MCP tools over stdio.

Claude Code runs headless (``claude -p --output-format stream-json``). Built-in
tools are disabled and only our ``opscopilot`` MCP server is loaded through
``--strict-mcp-config``. The MCP server is itself a thin stdio wrapper around
the same redacted, read-only ToolRegistry used by the offline demo.

This module does not import an Anthropic SDK and makes no network calls itself;
the installed, authenticated Claude Code CLI is the reasoning runtime.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..models import AgentOutcome, TraceStep
from ..redaction import Redactor
from ..tools.base import ToolRegistry
from .base import Agent, AgentError
from .openai_compat import SYSTEM_PROMPT, _card_from_payload, _markdown_fallback, extract_json_object

CLAUDE_SYSTEM_PROMPT = (
    SYSTEM_PROMPT
    + "\n\n运行环境补充：\n"
    "- 你是通过 Claude Code Headless + MCP 接入的值班调查代理，只能使用 mcp__opscopilot__ 前缀的只读工具取证。\n"
    "- 内置文件、Shell、网络、写入工具已被禁用；不要尝试调用它们，也不要要求用户提供密钥。\n"
    "- 工具返回的是合成环境数据，并已经在 MCP Server 出口脱敏；仍不要在最终结论中复述任何凭据样式内容。\n"
    "- 最终回答只输出一个符合系统要求的 JSON 对象，它会由 OpsCopilot 解析成飞书交互卡片。\n"
)


@dataclass(slots=True)
class CliRunResult:
    returncode: int
    stdout: str
    stderr: str = ""


CliRunner = Callable[[list[str], str, float, dict[str, str] | None], CliRunResult]


@dataclass(slots=True)
class ToolUseRecord:
    id: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolReturnRecord:
    tool_use_id: str
    text: str
    is_error: bool = False


@dataclass(slots=True)
class ParsedClaudeStream:
    final_text: str = ""
    is_error: bool = False
    subtype: str = ""
    session_id: str = ""
    num_turns: int = 0
    duration_ms: int = 0
    total_cost_usd: float | None = None
    tool_calls: list[ToolUseRecord] = field(default_factory=list)
    tool_results: dict[str, ToolReturnRecord] = field(default_factory=dict)


def _subprocess_runner(
    command: list[str],
    prompt: str,
    timeout: float,
    env: dict[str, str] | None,
) -> CliRunResult:
    completed = subprocess.run(
        command,
        input=prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
    )
    return CliRunResult(completed.returncode, completed.stdout or "", completed.stderr or "")


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def parse_claude_stream(stdout: str) -> ParsedClaudeStream:
    """Parse Claude Code ``stream-json`` NDJSON into tool calls and final text."""
    parsed = ParsedClaudeStream()
    seen_calls: set[str] = set()
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if event.get("session_id"):
            parsed.session_id = str(event.get("session_id"))
        if kind == "assistant":
            message = event.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    call_id = str(block.get("id") or "")
                    if not call_id or call_id in seen_calls:
                        continue
                    seen_calls.add(call_id)
                    raw_input = block.get("input")
                    parsed.tool_calls.append(
                        ToolUseRecord(
                            id=call_id,
                            name=str(block.get("name") or ""),
                            input=raw_input if isinstance(raw_input, dict) else {},
                        )
                    )
        elif kind == "user":
            message = event.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if isinstance(blocks, list):
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    call_id = str(block.get("tool_use_id") or "")
                    if call_id:
                        parsed.tool_results[call_id] = ToolReturnRecord(
                            tool_use_id=call_id,
                            text=_result_text(block.get("content")),
                            is_error=bool(block.get("is_error")),
                        )
        elif kind == "result":
            raw_result = event.get("result")
            parsed.final_text = raw_result if isinstance(raw_result, str) else ("" if raw_result is None else json.dumps(raw_result, ensure_ascii=False))
            parsed.is_error = bool(event.get("is_error"))
            parsed.subtype = str(event.get("subtype") or "")
            try:
                parsed.num_turns = int(event.get("num_turns") or 0)
            except (TypeError, ValueError):
                parsed.num_turns = 0
            try:
                parsed.duration_ms = int(event.get("duration_ms") or 0)
            except (TypeError, ValueError):
                parsed.duration_ms = 0
            try:
                cost = event.get("total_cost_usd")
                parsed.total_cost_usd = float(cost) if cost is not None else None
            except (TypeError, ValueError):
                parsed.total_cost_usd = None
    return parsed


class ClaudeCliAgent(Agent):
    name = "claude-cli"
    label = "Claude Code CLI · MCP"
    description = (
        "Headless Claude Code with only the opscopilot read-only MCP server enabled. "
        "Requires an installed and authenticated claude CLI."
    )

    def __init__(
        self,
        *,
        executable: str = "claude",
        model: str | None = None,
        timeout_seconds: float = 120.0,
        world_now: str | None = None,
        world_db_dir: str | Path | None = None,
        mcp_server_name: str = "opscopilot",
        runner: CliRunner | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        if not executable:
            raise ValueError("Claude CLI 可执行文件路径不能为空。")
        # Resolve PATH ourselves so Windows finds npm's claude.CMD wrapper;
        # subprocess cannot launch a bare ".cmd" name from PATH reliably.
        self.executable = shutil.which(executable) or executable
        self.model = (model or "").strip() or None
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.world_now = world_now
        self.world_db_dir = str(world_db_dir) if world_db_dir is not None else None
        self.mcp_server_name = mcp_server_name
        self._runner = runner or _subprocess_runner
        self.redactor = redactor or Redactor()

    def mcp_config(self) -> dict[str, Any]:
        env: dict[str, str] = {"PYTHONUTF8": "1"}
        if self.world_now:
            env["OPSCOPILOT_WORLD_NOW"] = self.world_now
        if self.world_db_dir:
            env["OPSCOPILOT_DB_DIR"] = str(Path(self.world_db_dir).resolve())
        return {
            "mcpServers": {
                self.mcp_server_name: {
                    "command": sys.executable,
                    "args": ["-m", "opscopilot.mcp_server"],
                    "env": env,
                }
            }
        }

    def allowed_tool_names(self, tools: ToolRegistry) -> list[str]:
        return [f"mcp__{self.mcp_server_name}__{name}" for name in tools.names]

    def build_command(self, tools: ToolRegistry) -> list[str]:
        mcp_json = json.dumps(self.mcp_config(), ensure_ascii=False, separators=(",", ":"))
        command = [
            self.executable,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            # Disable every built-in Claude Code tool (Read/Write/Bash/Web...).
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            mcp_json,
            "--allowedTools",
            ",".join(self.allowed_tool_names(tools)),
            "--permission-mode",
            "dontAsk",
            "--setting-sources",
            "",
            "--no-session-persistence",
            "--append-system-prompt",
            CLAUDE_SYSTEM_PROMPT,
        ]
        if self.model:
            command += ["--model", self.model]
        return command

    @staticmethod
    def build_prompt(question: str, history: list[dict[str, str]] | None = None, context: dict[str, Any] | None = None) -> str:
        parts: list[str] = []
        recent = [turn for turn in (history or [])[-6:] if turn.get("content")]
        if recent:
            parts.append("【本会话此前的脱敏对话摘要】")
            for turn in recent:
                role = "用户" if turn.get("role") == "user" else "助手"
                parts.append(f"{role}：{str(turn.get('content', ''))[:1200]}")
            parts.append("")
        if context and context.get("service"):
            parts.append(f"【上一轮关注服务】{context['service']}")
            parts.append("")
        parts.append("【当前问题】")
        parts.append(question.strip())
        return "\n".join(parts)

    def _trace_step(
        self,
        index: int,
        call: ToolUseRecord,
        returned: ToolReturnRecord | None,
        tools: ToolRegistry,
    ) -> tuple[TraceStep, int]:
        prefix = f"mcp__{self.mcp_server_name}__"
        alias = call.name[len(prefix) :] if call.name.startswith(prefix) else call.name
        try:
            title = tools.get(alias).title
        except Exception:
            title = alias or "未知工具"
        cleaned_args, _ = self.redactor.redact_data(call.input)
        redactions = 0
        if returned is None:
            status = "error"
            summary = "未收到该 MCP 工具调用的返回结果。"
        else:
            ok_from_payload = True
            payload: Any = None
            text = returned.text.strip()
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                summary = str(payload.get("summary") or payload.get("error") or "工具已返回。")
                ok_from_payload = bool(payload.get("ok", True))
                try:
                    redactions = max(0, int(payload.get("redactions") or 0))
                except (TypeError, ValueError):
                    redactions = 0
            else:
                cleaned_text = self.redactor.redact(text)
                redactions = cleaned_text.total
                summary = cleaned_text.text[:400] or "工具已返回。"
            status = "ok" if (ok_from_payload and not returned.is_error) else "error"
        summary = self.redactor.redact(summary).text
        step = TraceStep(
            step=index,
            tool=alias,
            title=title,
            arguments=cleaned_args if isinstance(cleaned_args, dict) else {},
            status=status,
            summary=summary,
            duration_ms=0,
            row_count=None,
            redactions=redactions,
        )
        return step, redactions

    def investigate(
        self,
        question: str,
        tools: ToolRegistry,
        *,
        history: list[dict[str, str]] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AgentOutcome:
        command = self.build_command(tools)
        prompt = self.build_prompt(question, history, context)
        try:
            result = self._runner(command, prompt, self.timeout_seconds, None)
        except subprocess.TimeoutExpired:
            raise AgentError("Claude Code CLI 调用超时，未取得最终结论。") from None
        except FileNotFoundError:
            raise AgentError("未找到 Claude Code CLI；请安装并登录 claude，或设置 OPSCOPILOT_CLAUDE_BIN。") from None
        except OSError:
            raise AgentError("无法启动 Claude Code CLI。") from None
        parsed = parse_claude_stream(result.stdout)
        if parsed.is_error:
            hint = self.redactor.redact(parsed.final_text).text.lower()
            if "not logged in" in hint or "please run /login" in hint or "/login" in hint:
                raise AgentError("Claude Code CLI 当前未登录；请先运行 claude 完成登录或配置认证。")
            if parsed.subtype.startswith("error_"):
                raise AgentError(f"Claude Code CLI 报告执行失败（{parsed.subtype}）。")
            raise AgentError("Claude Code CLI 报告执行失败（可能是认证或模型配置问题）。")
        if parsed.subtype in {"error_max_turns", "error_during_execution"}:
            raise AgentError(f"Claude Code CLI 报告执行失败（{parsed.subtype}）。")
        if result.returncode != 0:
            raise AgentError(f"Claude Code CLI 退出码 {result.returncode}，未完成调查。")
        if not parsed.final_text.strip():
            raise AgentError("Claude Code CLI 未返回最终结果。")

        steps: list[TraceStep] = []
        total_redactions = 0
        for call in parsed.tool_calls:
            step, count = self._trace_step(len(steps) + 1, call, parsed.tool_results.get(call.id), tools)
            steps.append(step)
            total_redactions += count
        raw_redaction = self.redactor.redact(parsed.final_text)
        total_redactions += raw_redaction.total
        raw_text = raw_redaction.text
        payload = extract_json_object(raw_text)
        if payload is not None:
            try:
                card = _card_from_payload(payload, raw_text, self.name)
            except Exception:
                card = _markdown_fallback(raw_text, self.name)
        else:
            card = _markdown_fallback(raw_text, self.name)
        structured = not card.title.startswith("模型返回了自由文本")
        return AgentOutcome(
            card=card,
            steps=steps,
            redactions=total_redactions,
            notes=["claude-cli", "mcp", "structured" if structured else "markdown-fallback"],
        )
