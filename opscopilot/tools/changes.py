"""Recent release lookup over synthetic change records."""

from __future__ import annotations

from typing import Any

from ..models import to_iso
from ..world import SyntheticWorld
from .base import Tool, ToolInputError, ToolOutput


class RecentChangesTool(Tool):
    name = "recent_changes"
    title = "核对近期发布"
    description = (
        "List recent synthetic deployments with their change notes. Use this to correlate "
        "the start of an incident with a release and inspect suspicious configuration changes."
    )
    parameters = {
        "type": "object",
        "properties": {
            "service": {
                "type": "string",
                "enum": list(SyntheticWorld.SERVICES),
                "description": "Service whose deployment history should be returned.",
            },
            "window_hours": {
                "type": "integer",
                "minimum": 1,
                "maximum": 168,
                "default": 24,
                "description": "Only include deployments within this many hours.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10,
                "default": 5,
                "description": "Maximum number of newest releases.",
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
        window = arguments.get("window_hours", 24)
        limit = arguments.get("limit", 5)
        if isinstance(window, bool) or not isinstance(window, int) or not 1 <= window <= 168:
            raise ToolInputError("window_hours 必须是 1 到 168 的整数。")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise ToolInputError("limit 必须是 1 到 10 的整数。")
        cutoff = self.world.now.timestamp() - window * 3600
        releases = [
            item
            for item in self.world.releases
            if item.service == service and item.deployed_at.timestamp() >= cutoff
        ]
        releases.sort(key=lambda item: item.deployed_at, reverse=True)
        releases = releases[:limit]
        data = [item.to_dict() for item in releases]
        for entry, source in zip(data, releases):
            entry["minutes_ago"] = round((self.world.now - source.deployed_at).total_seconds() / 60, 1)
        if releases:
            newest = releases[0]
            age = round((self.world.now - newest.deployed_at).total_seconds() / 60)
            summary = f"{service} 近 {window} 小时有 {len(releases)} 次发布，最近为 {newest.version}（约 {age} 分钟前）：{newest.title}。"
        else:
            summary = f"{service} 近 {window} 小时没有发布记录。"
        return ToolOutput(
            data={"service": service, "window_hours": window, "releases": data, "observed_at": to_iso(self.world.now)},
            summary=summary,
            row_count=len(releases),
        )
