"""Render the structured verdict as a Feishu interactive card or Markdown."""

from __future__ import annotations

from typing import Any

from .models import IncidentCard, Severity

_COLORS = {
    Severity.CRITICAL: "red",
    Severity.WARNING: "orange",
    Severity.INFO: "blue",
    Severity.SUCCESS: "green",
}
_LABELS = {
    Severity.CRITICAL: "严重异常",
    Severity.WARNING: "需要关注",
    Severity.INFO: "信息提示",
    Severity.SUCCESS: "已恢复 / 健康",
}
_ICONS = {
    Severity.CRITICAL: "🔴",
    Severity.WARNING: "🟠",
    Severity.INFO: "🔵",
    Severity.SUCCESS: "🟢",
}


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _md(text: Any, limit: int = 1500) -> str:
    return {"tag": "lark_md", "content": _clip(text, limit)}


class FeishuCardRenderer:
    """Produce a classic Feishu interactive-message card payload (JSON-serializable)."""

    def render(self, card: IncidentCard) -> dict[str, Any]:
        color = _COLORS.get(card.severity, "blue")
        elements: list[dict[str, Any]] = [
            {"tag": "div", "text": _md(f"**结论摘要**\n{card.summary}", 900)},
            {
                "tag": "div",
                "fields": [
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md", "content": f"**级别**\n{_LABELS.get(card.severity, '信息')}"},
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md", "content": f"**置信度**\n{card.confidence}%"},
                    },
                    {
                        "is_short": True,
                        "text": {"tag": "lark_md", "content": f"**关注服务**\n`{_clip(card.service or '未指定', 48)}`"},
                    },
                ],
            },
            {"tag": "hr"},
            {"tag": "div", "text": _md(f"**根因判断**\n{card.root_cause}", 1500)},
            {"tag": "div", "text": _md(f"**影响范围**\n{card.impact}", 900)},
        ]
        if card.evidence:
            lines = [
                f"• **[{_clip(item.source, 24)}] {_clip(item.label, 64)}**：{_clip(item.detail, 360)}"
                for item in card.evidence[:8]
            ]
            elements.append({"tag": "div", "text": _md("**关键证据**\n" + "\n".join(lines), 3000)})
        if card.timeline:
            lines = [
                f"• `{_clip(item.time, 28)}` **{_clip(item.label, 80)}** {_clip(item.detail, 180)}"
                for item in card.timeline[:8]
            ]
            elements.append({"tag": "div", "text": _md("**事件时间线**\n" + "\n".join(lines), 1600)})
        if card.next_actions:
            lines = [f"{index}. {_clip(action, 420)}" for index, action in enumerate(card.next_actions[:8], 1)]
            elements.append({"tag": "div", "text": _md("**建议的下一步**\n" + "\n".join(lines), 2200)})
        if card.caveats:
            elements.append(
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": "提示：" + _clip("；".join(card.caveats), 900)}
                    ],
                }
            )
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "note",
                "elements": [
                    {
                        "tag": "plain_text",
                        "content": f"OpsCopilot · {card.mode or 'unknown'} · {card.duration_ms} ms · {card.tool_calls} 次只读工具调用",
                    }
                ],
            }
        )
        return {
            "config": {"wide_screen_mode": True, "enable_forward": True, "update_multi": True},
            "header": {
                "template": color,
                "title": {"tag": "plain_text", "content": _clip(card.title, 120)},
            },
            "elements": elements,
        }


def render_markdown(card: IncidentCard) -> str:
    icon = _ICONS.get(card.severity, "🔵")
    lines = [f"{icon} {card.title}", f"置信度 {card.confidence}% · 服务 {card.service or 'N/A'} · {card.mode}", "", card.summary]
    lines += ["", "根因判断", card.root_cause]
    lines += ["", "影响范围", card.impact]
    if card.evidence:
        lines += ["", "关键证据"]
        lines += [f"- [{item.source}] {item.label}: {item.detail}" for item in card.evidence]
    if card.timeline:
        lines += ["", "事件时间线"]
        lines += [f"- {item.time} {item.label}: {item.detail}" for item in card.timeline]
    if card.next_actions:
        lines += ["", "建议的下一步"]
        lines += [f"{i}. {action}" for i, action in enumerate(card.next_actions, 1)]
    if card.caveats:
        lines += ["", "提示：" + "；".join(card.caveats)]
    return "\n".join(lines)
