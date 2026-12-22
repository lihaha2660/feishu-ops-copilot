"""Synthetic service health snapshots."""

from __future__ import annotations

from typing import Any

from ..world import SyntheticWorld
from .base import Tool, ToolInputError, ToolOutput

_LABELS = {"critical": "严重异常", "degraded": "降级", "healthy": "健康"}


class ServiceHealthTool(Tool):
    name = "get_service_health"
    title = "读取服务健康快照"
    description = (
        "Get the synthetic service health status, a short diagnostic summary and metrics "
        "compared with their baselines. Omit service to inspect every service."
    )
    parameters = {
        "type": "object",
        "properties": {
            "service": {
                "type": "string",
                "enum": list(SyntheticWorld.SERVICES),
                "description": "Optional service name. Omit to list all services.",
            }
        },
        "additionalProperties": False,
    }

    def __init__(self, world: SyntheticWorld) -> None:
        self.world = world

    def run(self, arguments: dict[str, Any]) -> ToolOutput:
        service = arguments.get("service")
        if service is not None and service not in self.world.SERVICES:
            raise ToolInputError(f"未知服务。可选值：{', '.join(self.world.SERVICES)}")
        names = [service] if service else list(self.world.SERVICES)
        snapshots = []
        for name in names:
            item = self.world.health[name].to_dict()
            item["observed_at"] = self.world.now.isoformat().replace("+00:00", "Z")
            snapshots.append(item)
        if service:
            current = snapshots[0]
            metric_text = "，".join(
                f"{metric['label']} {metric['value']} {metric['unit']}（基线 {metric['baseline']}）"
                for metric in current["metrics"][:2]
            )
            summary = f"{service} 当前状态：{_LABELS.get(current['status'], current['status'])}。{metric_text}。"
        else:
            abnormal = [item for item in snapshots if item["status"] != "healthy"]
            healthy = len(snapshots) - len(abnormal)
            summary = f"共巡检 {len(snapshots)} 个服务：{len(abnormal)} 个异常、{healthy} 个健康。"
            if abnormal:
                summary += " 需关注：" + "、".join(f"{item['service']}（{_LABELS.get(item['status'], item['status'])}）" for item in abnormal) + "。"
        return ToolOutput(
            data={"observed_at": self.world.now.isoformat().replace("+00:00", "Z"), "services": snapshots},
            summary=summary,
            row_count=len(snapshots),
        )
