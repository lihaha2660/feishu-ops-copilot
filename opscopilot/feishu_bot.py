"""Feishu long-connection adapter — the reference implementation of ChannelAdapter.

Requires ``pip install -r requirements-feishu.txt`` and a real Feishu app to
connect. The transport dependency is optional so the offline Web rehearsal and
tests run without it. Only text messages are handled by this compact adapter.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from .channels import DeliveryResult, InboundMessage
from .copilot import CopilotService

log = logging.getLogger("opscopilot.feishu")
_MENTION = re.compile(r"@_user_\d+\s*")
MAX_CARD_CONTENT = 28_000


def parse_text_event(event_data: Any) -> InboundMessage | None:
    """Extract a user text turn from a lark-oapi receive-v1 event object."""
    event = getattr(event_data, "event", None)
    message = getattr(event, "message", None)
    sender = getattr(event, "sender", None)
    if event is None or message is None or sender is None:
        return None
    sender_type = str(getattr(sender, "sender_type", "") or "").lower()
    if sender_type in {"app", "bot"}:
        return None
    if getattr(message, "message_type", "") != "text":
        return None
    sender_id = getattr(sender, "sender_id", None)
    user_id = str(getattr(sender_id, "open_id", "") or "")
    chat_id = str(getattr(message, "chat_id", "") or "")
    message_id = str(getattr(message, "message_id", "") or "")
    content = str(getattr(message, "content", "") or "{}")
    try:
        decoded = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    text = str(decoded.get("text") or "")
    text = _MENTION.sub("", text).strip()
    if not (chat_id and user_id and message_id and text):
        return None
    return InboundMessage(channel="feishu", chat_id=chat_id, user_id=user_id, message_id=message_id, text=text)


class FeishuBot:
    channel_id = "feishu"

    def __init__(self, service: CopilotService, app_id: str, app_secret: str) -> None:
        try:
            import lark_oapi as lark
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("缺少可选依赖 lark-oapi，请先执行 pip install -r requirements-feishu.txt") from exc
        if not app_id or not app_secret:
            raise ValueError("FEISHU_APP_ID 与 FEISHU_APP_SECRET 均不能为空。")
        self.service = service
        self._lark = lark
        self.app_id = app_id
        self._api = (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self._handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message)
            .build()
        )
        self._client = lark.ws.Client(
            app_id,
            app_secret,
            event_handler=self._handler,
            log_level=lark.LogLevel.WARNING,
        )

    def run(self) -> None:
        log.info("Connecting to Feishu long connection…")
        self._client.start()

    def parse_inbound(self, raw_event: Any) -> InboundMessage | None:
        return parse_text_event(raw_event)

    def deliver(self, incoming: InboundMessage, reply: Any) -> DeliveryResult:
        """Render a CopilotReply into a Feishu reply (interactive card or text)."""
        if reply.card is not None:
            payload = self.service.renderer.render(reply.card)
            content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if len(content.encode("utf-8")) > MAX_CARD_CONTENT:
                return self._reply_text(incoming.message_id, reply.card.summary[:1800])
            return self._reply(incoming.message_id, "interactive", content)
        if reply.message:
            return self._reply_text(incoming.message_id, reply.message)
        return DeliveryResult(False, detail="empty_reply")

    def _on_message(self, event_data: Any) -> None:
        incoming = self.parse_inbound(event_data)
        if incoming is None:
            return
        try:
            reply = self.service.ask(
                incoming.text,
                chat_id=incoming.chat_id,
                user_id=incoming.user_id,
                session_id=f"feishu-{incoming.chat_id}"[:80],
            )
            self.deliver(incoming, reply)
        except Exception as exc:  # never leak payloads into logs
            log.error("Failed to process a Feishu message: %s", type(exc).__name__)

    def _reply_text(self, message_id: str, text: str) -> DeliveryResult:
        return self._reply(message_id, "text", json.dumps({"text": text}, ensure_ascii=False))

    def _reply(self, message_id: str, msg_type: str, content: str) -> DeliveryResult:
        from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        response = self._api.im.v1.message.reply(request)
        if response.success():
            data = getattr(response, "data", None)
            return DeliveryResult(True, message_id=str(getattr(data, "message_id", "") or ""))
        log.warning("Feishu reply failed: code=%s msg=%s", response.code, response.msg)
        return DeliveryResult(False, detail=f"feishu_code_{response.code}")
