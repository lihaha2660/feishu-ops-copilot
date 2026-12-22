"""Agent interface: deterministic demo planner or an LLM-backed investigator."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from ..models import AgentOutcome
from ..tools.base import ToolRegistry


class AgentError(RuntimeError):
    """Raised when an online model cannot complete the investigation."""


class Agent(ABC):
    name: str
    label: str
    description: str

    @abstractmethod
    def investigate(
        self,
        question: str,
        tools: ToolRegistry,
        *,
        history: list[dict[str, str]] | None = None,
        context: dict[str, Any] | None = None,
    ) -> AgentOutcome:
        raise NotImplementedError
