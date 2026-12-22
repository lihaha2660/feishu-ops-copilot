"""Chat-channel boundary. Feishu is the reference, first-class adapter."""

from .base import ChannelAdapter, DeliveryResult, InboundMessage

__all__ = ["ChannelAdapter", "DeliveryResult", "InboundMessage"]
