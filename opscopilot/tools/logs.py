"""Synthetic log search tool with aggregated error codes."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from ..world import SyntheticWorld
from .base import Tool, ToolInputError, ToolOutput

_ERROR_CODE = re.compile(r"\berror_code=([A-Z][A-Z0-9_]+)")
_LEVEL_ORDER = ("ERROR", "WARN", "INFO", "DEBUG")


class SearchLogsTool(Tool):
    name = "search_logs"
    title = "检索运行日志"
    description = (
        "Search synthetic service logs in a recent time window. Returns severity counts, "
        "frequency of error_code values and a bounded sample of matching log lines. "
        "Use narrow keywords or levels when investigating a specific symptom."
    )
    parameters = {
        "type": "object",
        "properties": {
            "service": {
                "type": "string",
                "enum": list(SyntheticWorld.SERVICES),
                "description": "Service whose logs should be searched.",
            },
            "keyword": {
                "type": "string",
                "description": "Optional case-insensitive substring to match in the log message.",
            },
            "level": {
                "type": "string",
                "enum": ["ERROR", "WARN", "INFO", "DEBUG"],
                "description": "Optional exact severity filter.",
            },
            "window_minutes": {
                "type": "integer",
                "minimum": 1,
                "maximum": 120,
                "default": 30,
                "description": "Look back this many minutes from the synthetic world clock.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "default": 8,
                "description": "Maximum number of newest matching log lines to return as samples.",
            },
        },
        "required": ["service"],
        "additionalProperties": False,
    }

    def __init__(self, world: SyntheticWorld) -> None:
        self.world = world

    def run(self, arguments: dict[str, Any]) -> ToolOutput:
        service = arguments.get("service")
        if service not in self.world.SERVICES:
            raise ToolInputError(f"未知服务。可选值：{', '.join(self.world.SERVICES)}")
        keyword = arguments.get("keyword")
        if keyword is not None:
            if not isinstance(keyword, str) or len(keyword) > 100:
                raise ToolInputError("keyword 必须是长度不超过 100 的字符串。")
            keyword = keyword.strip() or None
        level = arguments.get("level")
        if level is not None:
            level = str(level).upper()
            if level not in _LEVEL_ORDER:
                raise ToolInputError("level 必须是 ERROR、WARN、INFO 或 DEBUG。")
        window = arguments.get("window_minutes", 30)
        limit = arguments.get("limit", 8)
        if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 120:
            raise ToolInputError("window_minutes 必须是 1 到 120 的整数。")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ToolInputError("limit 必须是 1 到 20 的整数。")

        cutoff = self.world.now.timestamp() - window * 60
        matched = []
        for record in self.world.logs:
            if record.service != service or record.timestamp.timestamp() < cutoff:
                continue
            if level is not None and record.level != level:
                continue
            if keyword is not None and keyword.casefold() not in record.message.casefold():
                continue
            matched.append(record)
        matched.sort(key=lambda item: item.timestamp, reverse=True)
        level_counts = Counter(item.level for item in matched)
        codes: Counter[str] = Counter()
        for item in matched:
            codes.update(_ERROR_CODE.findall(item.message))
        top_codes = [{"code": code, "count": count} for code, count in codes.most_common(4)]
        samples = [item.to_dict() for item in matched[:limit]]
        filters = []
        if level:
            filters.append(f"级别={level}")
        if keyword:
            filters.append(f"关键词={keyword!r}")
        filter_text = "，".join(filters) if filters else "无额外过滤"
        if matched:
            level_text = "、".join(f"{name} {level_counts[name]}" for name in _LEVEL_ORDER if level_counts[name])
            summary = f"{service} 最近 {window} 分钟匹配 {len(matched)} 条日志（{filter_text}）：{level_text}。"
            if top_codes:
                summary += " 高频错误码：" + "、".join(f"{item['code']}×{item['count']}" for item in top_codes[:2]) + "。"
        else:
            summary = f"{service} 最近 {window} 分钟未匹配到符合条件的日志（{filter_text}）。"
        return ToolOutput(
            data={
                "service": service,
                "window_minutes": window,
                "matched": len(matched),
                "levels": {name: level_counts[name] for name in _LEVEL_ORDER if level_counts[name]},
                "top_error_codes": top_codes,
                "samples_newest_first": samples,
            },
            summary=summary,
            row_count=len(matched),
        )
