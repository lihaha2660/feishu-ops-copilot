from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from opscopilot.cards import FeishuCardRenderer
from opscopilot.channels import ChannelAdapter, InboundMessage
from opscopilot.feishu_bot import FeishuBot, parse_text_event
from opscopilot.models import IncidentCard, Severity


def event(message_type="text", content=None, sender_type="user"):
    payload = {"text": "@_user_1 支付回调为什么超时？"} if content is None else content
    return SimpleNamespace(
        event=SimpleNamespace(
            sender=SimpleNamespace(sender_type=sender_type, sender_id=SimpleNamespace(open_id="ou_demo_user")),
            message=SimpleNamespace(message_type=message_type, content=json.dumps(payload, ensure_ascii=False), chat_id="oc_demo_chat", message_id="om_demo_msg"),
        )
    )


class FeishuAdapterParsingTests(unittest.TestCase):
    def test_extracts_text_and_strips_mentions(self) -> None:
        parsed = parse_text_event(event())
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.chat_id, "oc_demo_chat")
        self.assertEqual(parsed.user_id, "ou_demo_user")
        self.assertEqual(parsed.message_id, "om_demo_msg")
        self.assertEqual(parsed.text, "支付回调为什么超时？")
        self.assertEqual(parsed.channel, "feishu")
        self.assertIsInstance(parsed, InboundMessage)

    def test_feishu_bot_satisfies_channel_adapter_contract(self) -> None:
        # Structural check without importing the optional lark-oapi dependency.
        bot = object.__new__(FeishuBot)
        self.assertIsInstance(bot, ChannelAdapter)
        self.assertEqual(bot.channel_id, "feishu")
        self.assertIsNone(bot.parse_inbound(SimpleNamespace(event=None)))

    def test_ignores_bots_non_text_empty_and_malformed(self) -> None:
        self.assertIsNone(parse_text_event(event(sender_type="app")))
        self.assertIsNone(parse_text_event(event(message_type="image")))
        self.assertIsNone(parse_text_event(event(content={"text": "@_user_1   "})))
        self.assertIsNone(parse_text_event(event(content="not-json-object")))
        self.assertIsNone(parse_text_event(SimpleNamespace(event=None)))

    def test_card_payload_is_serializable_for_reply_api(self) -> None:
        card = IncidentCard(
            title="合成故障",
            severity=Severity.WARNING,
            confidence=80,
            summary="合成摘要",
            root_cause="合成根因",
            impact="合成影响",
            next_actions=["观察指标"],
            service="demo-service",
        )
        payload = FeishuCardRenderer().render(card)
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(json.loads(encoded)["header"]["template"], "orange")
        self.assertLess(len(encoded.encode("utf-8")), 28000)


if __name__ == "__main__":
    unittest.main()
