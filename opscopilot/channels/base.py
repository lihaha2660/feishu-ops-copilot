"""Stable boundary for chat channels such as Feishu, WeCom or DingTalk.

Everything inside ``CopilotService`` (policy, investigation, card model, audit)
is channel-independent. An adapter only translates native events into an
``InboundMessage`` and renders/delivers a ``CopilotReply`` back to its channel.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """A normalized human text message mentioned to / sent to the bot."""

    channel: str
    chat_id: str
    user_id: str
    message_id: str
    text: str


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    delivered: bool
    message_id: str = ""
    detail: str = ""


@runtime_checkable
class ChannelAdapter(Protocol):
    """Minimal contract for a corporate chat transport.

    Feishu is implemented by :class:`opscopilot.feishu_bot.FeishuBot`.
    Future WeCom / DingTalk adapters only need to provide these capabilities;
    they reuse the same access control, tool registry, verdict card and audit.
    """

    channel_id: str

    def parse_inbound(self, raw_event: Any) -> InboundMessage | None:
        """Return a normalized user turn, or ``None`` for ignored events."""

    def deliver(self, incoming: InboundMessage, reply: Any) -> DeliveryResult:
        """Send a reply back to the originating chat as a native card / text."""
