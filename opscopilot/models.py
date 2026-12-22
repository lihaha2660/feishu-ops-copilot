"""Shared, dependency-free data models for the copilot."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(value: datetime) -> str:
    """Return a compact UTC timestamp that SQLite and JavaScript both parse."""
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class Severity(str, Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"
    SUCCESS = "success"

    @classmethod
    def parse(cls, value: object, default: "Severity | None" = None) -> "Severity":
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().lower()
        aliases = {
            "high": cls.CRITICAL,
            "red": cls.CRITICAL,
            "error": cls.CRITICAL,
            "medium": cls.WARNING,
            "amber": cls.WARNING,
            "orange": cls.WARNING,
            "normal": cls.INFO,
            "blue": cls.INFO,
            "ok": cls.SUCCESS,
            "green": cls.SUCCESS,
            "resolved": cls.SUCCESS,
        }
        if text in {item.value for item in cls}:
            return cls(text)
        if text in aliases:
            return aliases[text]
        if default is not None:
            return default
        raise ValueError(f"Unknown severity: {value!r}")


@dataclass(slots=True)
class Evidence:
    source: str
    label: str
    detail: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(slots=True)
class TimelineEvent:
    time: str
    label: str
    detail: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(slots=True)
class IncidentCard:
    """A structured answer that can be rendered to a chat card or JSON."""

    title: str
    severity: Severity
    confidence: int
    summary: str
    root_cause: str
    impact: str
    evidence: list[Evidence] = field(default_factory=list)
    timeline: list[TimelineEvent] = field(default_factory=list)
    next_actions: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    service: str = ""
    generated_at: str = ""
    mode: str = ""
    duration_ms: int = 0
    tool_calls: int = 0

    def __post_init__(self) -> None:
        self.title = str(self.title).strip() or "排查结果"
        self.severity = Severity.parse(self.severity, default=Severity.INFO)
        self.confidence = max(0, min(100, int(self.confidence)))
        if not self.generated_at:
            self.generated_at = to_iso(utc_now())

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "severity": self.severity.value,
            "confidence": self.confidence,
            "summary": self.summary,
            "root_cause": self.root_cause,
            "impact": self.impact,
            "evidence": [item.to_dict() for item in self.evidence],
            "timeline": [item.to_dict() for item in self.timeline],
            "next_actions": list(self.next_actions),
            "caveats": list(self.caveats),
            "service": self.service,
            "generated_at": self.generated_at,
            "mode": self.mode,
            "duration_ms": self.duration_ms,
            "tool_calls": self.tool_calls,
        }


@dataclass(slots=True)
class ToolResult:
    """Result returned by the tool registry. ``data`` is model-facing content."""

    ok: bool
    data: Any = None
    summary: str = ""
    row_count: int | None = None
    error: str | None = None
    redactions: int = 0
    duration_ms: int = 0
    tool: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)

    def model_content(self) -> str:
        """Serialize a bounded, already-redacted payload for an LLM tool message."""
        import json

        payload: dict[str, Any] = {"ok": self.ok, "summary": self.summary, "data": self.data}
        if not self.ok and self.error:
            payload["error"] = self.error
        if self.redactions:
            payload["redactions"] = self.redactions
        return json.dumps(
            payload,
            ensure_ascii=False,
            default=str,
        )


@dataclass(slots=True)
class TraceStep:
    step: int
    tool: str
    title: str
    arguments: dict[str, Any]
    status: str
    summary: str
    duration_ms: int
    row_count: int | None = None
    redactions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AgentOutcome:
    card: IncidentCard
    steps: list[TraceStep] = field(default_factory=list)
    redactions: int = 0
    notes: list[str] = field(default_factory=list)
    context: dict[str, Any] = field(default_factory=dict)
