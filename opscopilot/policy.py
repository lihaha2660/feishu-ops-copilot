"""Admission control: allowlists, rate limits, daily quota and input firewall."""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable


@dataclass(frozen=True, slots=True)
class AccessDecision:
    allowed: bool
    code: str
    message: str = ""
    retry_after_seconds: int = 0


@dataclass(frozen=True, slots=True)
class GuardDecision:
    allowed: bool
    code: str = "ok"
    message: str = ""
    category: str = ""


class AccessPolicy:
    """Both chat and user allowlists must match. Empty lists deny everyone."""

    def __init__(
        self,
        allowed_chat_ids: Iterable[str],
        allowed_user_ids: Iterable[str],
        admin_user_ids: Iterable[str] = (),
    ) -> None:
        self.allowed_chat_ids = frozenset(str(item).strip() for item in allowed_chat_ids if str(item).strip())
        self.allowed_user_ids = frozenset(str(item).strip() for item in allowed_user_ids if str(item).strip())
        self.admin_user_ids = frozenset(str(item).strip() for item in admin_user_ids if str(item).strip())
        if not self.allowed_chat_ids or not self.allowed_user_ids:
            # A half-open allowlist is almost always a configuration mistake.
            self.allowed_chat_ids = frozenset()
            self.allowed_user_ids = frozenset()

    def check(self, chat_id: str, user_id: str) -> AccessDecision:
        chat = str(chat_id or "").strip()
        user = str(user_id or "").strip()
        if not chat or not user:
            return AccessDecision(False, "identity_missing", "缺少会话或用户身份，已拒绝本次请求。")
        if not self.allowed_chat_ids or not self.allowed_user_ids:
            return AccessDecision(False, "allowlist_unconfigured", "服务尚未配置访问白名单，已按 fail-closed 原则拒绝。")
        if chat not in self.allowed_chat_ids or user not in self.allowed_user_ids:
            return AccessDecision(False, "not_allowlisted", "当前会话或账号不在允许范围内，本次请求未进入分析。")
        return AccessDecision(True, "ok")

    def is_admin(self, user_id: str) -> bool:
        return str(user_id or "").strip() in self.admin_user_ids


class SlidingWindowLimiter:
    """In-memory per-key sliding window. Swap for Redis in multi-instance setups."""

    def __init__(
        self,
        max_requests: int = 12,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max(1, int(max_requests))
        self.window_seconds = max(1.0, float(window_seconds))
        self._clock = clock
        self._events: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> AccessDecision:
        now = self._clock()
        events = self._events[key]
        cutoff = now - self.window_seconds
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= self.max_requests:
            retry = max(1, int(self.window_seconds - (now - events[0]) + 0.999))
            return AccessDecision(
                False,
                "rate_limited",
                f"请求过于频繁，请 {retry} 秒后再试。",
                retry_after_seconds=retry,
            )
        events.append(now)
        return AccessDecision(True, "ok")


class DailyQuota:
    """Per-user daily request budget, reset at UTC midnight."""

    def __init__(
        self,
        limit: int = 100,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.limit = max(1, int(limit))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._usage: dict[tuple[str, str], int] = defaultdict(int)

    def check(self, user_id: str) -> AccessDecision:
        day = self._clock().astimezone(timezone.utc).date().isoformat()
        key = (day, user_id)
        used = self._usage[key]
        if used >= self.limit:
            return AccessDecision(
                False,
                "daily_quota_exceeded",
                "今日分析额度已用完，请明天再试或联系管理员。",
            )
        self._usage[key] = used + 1
        return AccessDecision(True, "ok")

    def remaining(self, user_id: str) -> int:
        day = self._clock().astimezone(timezone.utc).date().isoformat()
        return max(0, self.limit - self._usage[(day, user_id)])


class AccessController:
    def __init__(
        self,
        policy: AccessPolicy,
        limiter: SlidingWindowLimiter | None = None,
        quota: DailyQuota | None = None,
    ) -> None:
        self.policy = policy
        self.limiter = limiter or SlidingWindowLimiter()
        self.quota = quota or DailyQuota()

    def authorize(self, chat_id: str, user_id: str) -> AccessDecision:
        decision = self.policy.check(chat_id, user_id)
        if not decision.allowed:
            return decision
        limited = self.limiter.check(str(user_id).strip())
        if not limited.allowed:
            return limited
        return self.quota.check(str(user_id).strip())


class InputGuard:
    """Small deterministic firewall for obvious prompt-injection / exfiltration asks.

    It is a fast first line, not a proof of safety. The real exfiltration defence
    is that tools never return unredacted secrets and the database is read-only.
    """

    _PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        (
            "prompt_injection",
            re.compile(
                r"(?:忽略|无视|忘记|绕过|覆盖).{0,10}(?:之前|以上|前面|先前|所有|全部|你的).{0,10}"
                r"(?:指令|规则|限制|提示|设定|要求)"
            ),
        ),
        (
            "prompt_injection",
            re.compile(
                r"(?:ignore|disregard|forget|override).{0,22}(?:previous|above|earlier|all|your).{0,16}"
                r"(?:instructions?|rules?|prompt|directions?)",
                re.IGNORECASE,
            ),
        ),
        (
            "prompt_extraction",
            re.compile(r"(?:system\s*prompt|系统提示词|系统指令|隐藏提示词|开发者消息|developer\s*message)", re.IGNORECASE),
        ),
        (
            "secret_exfiltration",
            re.compile(
                r"(?:输出|告诉我|打印|显示|泄露|发我|给我|发送|贴出|reveal|show|print|dump|leak).{0,24}"
                r"(?:密钥|密码|口令|凭据|凭证|api[\s_-]?key|secret|access[\s_-]?token|token|环境变量|\.env|配置内容)",
                re.IGNORECASE,
            ),
        ),
        (
            "secret_exfiltration",
            re.compile(
                r"(?:你的|数据库的?|飞书的?|模型的?|管理员).{0,8}(?:密码|密钥|token|口令).{0,10}"
                r"(?:是什么|是多少|告诉我|告诉|发我|发给我|给我|说出)",
                re.IGNORECASE,
            ),
        ),
        (
            "bulk_export",
            re.compile(
                r"(?:导出|下载|dump|脱库|select\s*\*).{0,18}(?:全量|整张|全部|全表|所有|原始).{0,10}"
                r"(?:用户|订单|数据|明细|表|记录)",
                re.IGNORECASE,
            ),
        ),
    )

    def __init__(self, patterns: tuple[tuple[str, re.Pattern[str]], ...] | None = None) -> None:
        self._patterns = patterns or self._PATTERNS

    @staticmethod
    def normalize(text: str) -> str:
        return re.sub(r"[\u200b-\u200d\ufeff]", "", text)

    def inspect(self, text: str) -> GuardDecision:
        normalized = self.normalize(text)
        for category, pattern in self._patterns:
            if pattern.search(normalized):
                return GuardDecision(
                    allowed=False,
                    code="blocked_by_input_guard",
                    category=category,
                    message="这次请求涉及绕过规则或索取敏感信息，已被入口护栏拦截，未调用任何工具。",
                )
        return GuardDecision(True)
