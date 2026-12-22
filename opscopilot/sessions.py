"""Short-lived conversation memory with bounded size."""

from __future__ import annotations

import copy
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(slots=True)
class SessionState:
    session_id: str
    turns: list[dict[str, str]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    updated_at: float = 0.0


class SessionStore:
    def __init__(
        self,
        ttl_seconds: float = 1800.0,
        max_turns: int = 8,
        max_sessions: int = 1000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.max_turns = max(1, int(max_turns))
        self.max_sessions = max(1, int(max_sessions))
        self._clock = clock
        self._data: OrderedDict[str, SessionState] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        expired = [key for key, value in self._data.items() if now - value.updated_at > self.ttl_seconds]
        for key in expired:
            self._data.pop(key, None)
        while len(self._data) > self.max_sessions:
            self._data.popitem(last=False)

    def get(self, session_id: str) -> SessionState:
        with self._lock:
            now = self._clock()
            self._prune(now)
            current = self._data.get(session_id)
            if current is None:
                return SessionState(session_id=session_id)
            self._data.move_to_end(session_id)
            return copy.deepcopy(current)

    def save(self, state: SessionState) -> None:
        with self._lock:
            now = self._clock()
            self._prune(now)
            state.updated_at = now
            if len(state.turns) > self.max_turns * 2:
                state.turns = state.turns[-self.max_turns * 2 :]
            self._data[state.session_id] = copy.deepcopy(state)
            self._data.move_to_end(state.session_id)
            self._prune(now)

    def reset(self, session_id: str) -> None:
        with self._lock:
            self._data.pop(session_id, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
