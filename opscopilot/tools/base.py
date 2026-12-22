"""Tool abstraction and a registry that redacts every result before release."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Iterable

from ..models import ToolResult
from ..redaction import Redactor


class ToolInputError(ValueError):
    """Safe-to-show validation error raised by a tool."""


@dataclass(slots=True)
class ToolOutput:
    data: Any
    summary: str
    row_count: int | None = None


class Tool(ABC):
    name: str
    title: str
    description: str
    parameters: dict[str, Any]

    @abstractmethod
    def run(self, arguments: dict[str, Any]) -> ToolOutput:
        raise NotImplementedError

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool], redactor: Redactor | None = None) -> None:
        self._tools = {tool.name: tool for tool in tools}
        self.redactor = redactor or Redactor()

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise ToolInputError(f"未知工具：{name}") from exc

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.schema() for tool in self._tools.values()]

    def describe(self) -> str:
        return "\n".join(f"- {tool.name}: {tool.description}" for tool in self._tools.values())

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        start = time.perf_counter()
        args = arguments if isinstance(arguments, dict) else {}
        cleaned_args, _ = self.redactor.redact_data(args)
        try:
            tool = self.get(name)
        except ToolInputError as exc:
            return ToolResult(
                ok=False,
                error=str(exc),
                summary="请求了不存在的工具。",
                tool=name,
                arguments=cleaned_args,
                duration_ms=max(1, round((time.perf_counter() - start) * 1000)),
            )
        try:
            output = tool.run(args)
        except ToolInputError as exc:
            message = self.redactor.redact(str(exc)).text
            return ToolResult(
                ok=False,
                error=message,
                summary=message,
                tool=name,
                arguments=cleaned_args,
                duration_ms=max(1, round((time.perf_counter() - start) * 1000)),
            )
        except Exception as exc:  # keep internal details out of the tool channel
            return ToolResult(
                ok=False,
                error=f"工具执行异常（{type(exc).__name__}）",
                summary="工具执行失败，未能取得该维度证据。",
                tool=name,
                arguments=cleaned_args,
                duration_ms=max(1, round((time.perf_counter() - start) * 1000)),
            )
        cleaned_data, findings = self.redactor.redact_data(output.data)
        summary = self.redactor.redact(output.summary).text
        return ToolResult(
            ok=True,
            data=cleaned_data,
            summary=summary,
            row_count=output.row_count,
            redactions=sum(item.count for item in findings),
            tool=name,
            arguments=cleaned_args,
            duration_ms=max(1, round((time.perf_counter() - start) * 1000)),
        )
