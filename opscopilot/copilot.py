"""Application service orchestrating access control, investigation and delivery."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .agents.base import Agent, AgentError
from .audit import AuditLog
from .cards import FeishuCardRenderer
from .models import Evidence, IncidentCard, Severity, TraceStep
from .policy import AccessController, InputGuard
from .redaction import Redactor
from .sessions import SessionStore
from .tools.base import ToolRegistry

MAX_QUESTION_LENGTH = 2000


@dataclass(slots=True)
class CopilotReply:
    ok: bool
    request_id: str
    session_id: str
    blocked: bool = False
    reason_code: str = ""
    message: str = ""
    card: IncidentCard | None = None
    steps: list[TraceStep] = field(default_factory=list)
    redactions: int = 0
    duration_ms: int = 0
    mode: str = ""
    guardrails: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, renderer: FeishuCardRenderer | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "request_id": self.request_id,
            "session_id": self.session_id,
            "blocked": self.blocked,
            "reason_code": self.reason_code,
            "message": self.message,
            "card": self.card.to_dict() if self.card is not None else None,
            "steps": [step.to_dict() for step in self.steps],
            "redactions": self.redactions,
            "duration_ms": self.duration_ms,
            "mode": self.mode,
            "guardrails": self.guardrails,
        }
        if renderer is not None and self.card is not None:
            payload["feishu_card"] = renderer.render(self.card)
        return payload


class CopilotService:
    def __init__(
        self,
        *,
        agent: Agent,
        tools: ToolRegistry,
        access: AccessController,
        sessions: SessionStore | None = None,
        audit: AuditLog | None = None,
        input_guard: InputGuard | None = None,
        redactor: Redactor | None = None,
        renderer: FeishuCardRenderer | None = None,
    ) -> None:
        self.agent = agent
        self.tools = tools
        self.access = access
        self.sessions = sessions or SessionStore()
        self.redactor = redactor or tools.redactor
        self.audit = audit or AuditLog(redactor=self.redactor)
        self.input_guard = input_guard or InputGuard()
        self.renderer = renderer or FeishuCardRenderer()

    # ---------------------------------------------------------------- public
    def ask(self, question: str, *, chat_id: str, user_id: str, session_id: str | None = None) -> CopilotReply:
        started = time.perf_counter()
        request_id = uuid.uuid4().hex[:12]
        session_key = (session_id or chat_id or "default").strip()[:80] or "default"
        raw = question if isinstance(question, str) else ""
        text = raw.strip()

        def elapsed() -> int:
            return max(1, round((time.perf_counter() - started) * 1000))

        preview = self.redactor.redact(text).text[:120]
        self.audit.record("request_received", chat_id=chat_id, user_id=user_id, request_id=request_id, preview=preview)

        if not text or len(text) > MAX_QUESTION_LENGTH:
            self.audit.record(
                "request_rejected",
                "invalid_length",
                request_id=request_id,
                reason="empty_or_too_long",
                chat_id=chat_id,
                user_id=user_id,
            )
            return CopilotReply(
                ok=False,
                request_id=request_id,
                session_id=session_key,
                blocked=True,
                reason_code="invalid_question",
                message=f"问题不能为空，且不能超过 {MAX_QUESTION_LENGTH} 个字符。",
                duration_ms=elapsed(),
                mode="guardrail",
                guardrails=self._guardrails(access="passed", input_status="invalid"),
            )

        decision = self.access.authorize(chat_id, user_id)
        if not decision.allowed:
            self.audit.record(
                "access_denied",
                decision.code,
                request_id=request_id,
                chat_id=chat_id,
                user_id=user_id,
                retry_after_seconds=decision.retry_after_seconds,
            )
            return CopilotReply(
                ok=False,
                request_id=request_id,
                session_id=session_key,
                blocked=True,
                reason_code=decision.code,
                message=decision.message,
                duration_ms=elapsed(),
                mode="guardrail",
                guardrails=self._guardrails(access=decision.code, input_status="not_run"),
            )

        guard = self.input_guard.inspect(text)
        if not guard.allowed:
            self.audit.record(
                "input_guard_blocked",
                guard.category,
                request_id=request_id,
                chat_id=chat_id,
                user_id=user_id,
                preview=preview,
            )
            return CopilotReply(
                ok=False,
                request_id=request_id,
                session_id=session_key,
                blocked=True,
                reason_code=guard.code,
                message=guard.message,
                duration_ms=elapsed(),
                mode="guardrail",
                guardrails=self._guardrails(access="passed", input_status="blocked", category=guard.category),
            )

        # Redact the user turn before it reaches the model or persistent memory.
        safe_question = self.redactor.redact(text).text
        state = self.sessions.get(session_key)
        history = list(state.turns)
        self.audit.record(
            "investigation_started",
            request_id=request_id,
            agent=self.agent.name,
            chat_id=chat_id,
            user_id=user_id,
        )

        try:
            outcome = self.agent.investigate(
                safe_question,
                self.tools,
                history=history,
                context=dict(state.metadata),
            )
        except AgentError as exc:
            safe_reason = self.redactor.redact(str(exc)).text
            outcome = self._agent_failure(safe_reason)
        except Exception as exc:  # do not leak internals or secrets to the chat
            outcome = self._agent_failure(f"调查代理内部异常（{type(exc).__name__}）。")

        card = outcome.card
        extra_redactions = self._redact_card(card)
        card.mode = card.mode or self.agent.name
        card.duration_ms = elapsed()
        card.tool_calls = len(outcome.steps)
        redaction_total = outcome.redactions + extra_redactions

        for step in outcome.steps:
            self.audit.record(
                "tool_call",
                step.status,
                request_id=request_id,
                chat_id=chat_id,
                user_id=user_id,
                tool=step.tool,
                step=step.step,
                summary=step.summary,
                duration_ms=step.duration_ms,
                rows=step.row_count,
                redactions=step.redactions,
            )
        state.turns.append({"role": "user", "content": safe_question[:500]})
        state.turns.append({"role": "assistant", "content": f"{card.title}。{card.summary}"[:1200]})
        if outcome.context:
            state.metadata.update(outcome.context)
        self.sessions.save(state)
        self.audit.record(
            "investigation_completed",
            request_id=request_id,
            chat_id=chat_id,
            user_id=user_id,
            agent=self.agent.name,
            severity=card.severity.value,
            confidence=card.confidence,
            duration_ms=card.duration_ms,
            tool_calls=card.tool_calls,
            redactions=redaction_total,
        )
        tools_used = {step.tool for step in outcome.steps}
        return CopilotReply(
            ok=True,
            request_id=request_id,
            session_id=session_key,
            card=card,
            steps=list(outcome.steps),
            redactions=redaction_total,
            duration_ms=card.duration_ms,
            mode=card.mode,
            guardrails=self._guardrails(
                access="passed",
                input_status="passed",
                tool_status="enforced" if outcome.steps else "not_used",
                sql_status="enforced" if "query_readonly" in tools_used else "not_used",
                redaction_count=redaction_total,
                tool_errors=sum(1 for step in outcome.steps if step.status != "ok"),
            ),
        )

    def reset_session(self, session_id: str) -> None:
        self.sessions.reset(session_id)
        self.audit.record("session_reset", session_id=session_id)

    def recent_audit(self, limit: int = 50) -> list[dict[str, Any]]:
        return [event.to_dict() for event in self.audit.recent(limit)]

    # --------------------------------------------------------------- helpers
    def _redact_card(self, card: IncidentCard) -> int:
        count = 0

        def clean(value: str) -> str:
            nonlocal count
            result = self.redactor.redact(str(value))
            count += result.total
            return result.text

        card.title = clean(card.title)
        card.summary = clean(card.summary)
        card.root_cause = clean(card.root_cause)
        card.impact = clean(card.impact)
        card.service = clean(card.service)
        for item in card.evidence:
            item.source = clean(item.source)
            item.label = clean(item.label)
            item.detail = clean(item.detail)
        for event in card.timeline:
            event.time = clean(event.time)
            event.label = clean(event.label)
            event.detail = clean(event.detail)
        card.next_actions = [clean(action) for action in card.next_actions]
        card.caveats = [clean(caveat) for caveat in card.caveats]
        return count

    def _agent_failure(self, reason: str) -> Any:
        from .models import AgentOutcome

        card = IncidentCard(
            title="调查代理暂时不可用",
            severity=Severity.WARNING,
            confidence=0,
            summary="本次没有完成分析，也没有执行任何变更。访问控制与只读护栏保持生效。",
            root_cause="模型调用失败或超时，无法获得根因判断。",
            impact="未产出排查结论。",
            evidence=[Evidence("运行状态", "降级原因", reason)],
            next_actions=["稍后重试；若持续失败，请检查模型端点、密钥配置或服务端日志。"],
            caveats=["错误信息已脱敏，不含模型返回的原始内容。"],
            mode="degraded",
        )
        return AgentOutcome(card=card, notes=["agent-error"])

    @staticmethod
    def _guardrails(
        *,
        access: str,
        input_status: str,
        tool_status: str = "not_used",
        sql_status: str = "not_used",
        redaction_count: int = 0,
        category: str = "",
        tool_errors: int = 0,
    ) -> dict[str, Any]:
        return {
            "access": {"status": "passed" if access == "passed" else "blocked", "code": access},
            "input_firewall": {"status": input_status, "category": category},
            "tool_scope": {"status": tool_status, "policy": "read_only_allowlist"},
            "sql_guard": {"status": sql_status, "policy": "ro+authorizer+query_only+limits"},
            "redaction": {"status": "applied" if redaction_count else "clean", "count": redaction_count},
            "tool_errors": tool_errors,
        }
