"""In-memory, redacted audit trail designed for a local demo."""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .redaction import Redactor


@dataclass(slots=True)
class AuditEvent:
    id: int
    timestamp: str
    action: str
    outcome: str
    chat_id: str
    user_id: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.timestamp,
            "action": self.action,
            "outcome": self.outcome,
            "chat_id": self.chat_id,
            "user_id": self.user_id,
            "detail": self.detail,
        }


class AuditLog:
    def __init__(self, capacity: int = 500, redactor: Redactor | None = None) -> None:
        self._events: deque[AuditEvent] = deque(maxlen=max(10, capacity))
        self._lock = threading.Lock()
        self._next_id = 1
        self._redactor = redactor or Redactor()

    def record(
        self,
        action: str,
        outcome: str = "ok",
        *,
        chat_id: str = "",
        user_id: str = "",
        **detail: Any,
    ) -> AuditEvent:
        cleaned, _ = self._redactor.redact_data(detail)
        with self._lock:
            event = AuditEvent(
                id=self._next_id,
                timestamp=datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                action=action,
                outcome=outcome,
                chat_id=chat_id,
                user_id=user_id,
                detail=cleaned,
            )
            self._next_id += 1
            self._events.append(event)
            return event

    def recent(self, limit: int = 50) -> list[AuditEvent]:
        limit = max(1, min(int(limit), self._events.maxlen or 500))
        with self._lock:
            return list(self._events)[-limit:]

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
