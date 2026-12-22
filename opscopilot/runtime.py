"""Compose the demo application from environment-friendly settings."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .agents import Agent, ClaudeCliAgent, DemoAgent, OpenAICompatibleAgent
from .audit import AuditLog
from .copilot import CopilotService
from .models import to_iso
from .policy import AccessController, AccessPolicy, DailyQuota, SlidingWindowLimiter
from .sessions import SessionStore
from .tools import RecentChangesTool, ReadonlySqlTool, SearchLogsTool, ServiceHealthTool, ToolRegistry
from .world import SyntheticWorld

DEFAULT_DB_DIR = ".opscopilot-runtime"
_ENV_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


@dataclass(slots=True)
class Runtime:
    service: CopilotService
    world: SyntheticWorld
    tools: ToolRegistry

    def close(self) -> None:
        self.world.close()

    def __enter__(self) -> "Runtime":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def split_csv(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def load_dotenv(path: str | Path = ".env") -> bool:
    """Load a simple KEY=VALUE file without overriding real environment variables.

    This is intentionally small: comments, optional leading ``export`` and
    matching single/double quotes are supported. No variable interpolation.
    """
    file = Path(path)
    if not file.is_file():
        return False
    loaded = False
    for raw_line in file.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        match = _ENV_LINE.match(line)
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key not in os.environ:
            os.environ[key] = value
            loaded = True
    return loaded


def build_agent(mode: str, world: SyntheticWorld) -> Agent:
    selected = (mode or "demo").strip().lower()
    if selected == "demo":
        return DemoAgent(world)
    if selected in {"claude", "claude-cli", "claude-code"}:
        executable = os.getenv("OPSCOPILOT_CLAUDE_BIN", "claude").strip() or "claude"
        model = os.getenv("OPSCOPILOT_CLAUDE_MODEL", "").strip() or None
        try:
            timeout = float(os.getenv("OPSCOPILOT_CLAUDE_TIMEOUT", "120"))
        except ValueError as exc:
            raise ValueError("OPSCOPILOT_CLAUDE_TIMEOUT 必须是数字（秒）。") from exc
        if timeout <= 0:
            raise ValueError("OPSCOPILOT_CLAUDE_TIMEOUT 必须大于 0。")
        db_root = Path(world.db_path).parent.parent if world.db_path is not None else None
        return ClaudeCliAgent(
            executable=executable,
            model=model,
            timeout_seconds=timeout,
            world_now=to_iso(world.now),
            world_db_dir=db_root,
        )
    if selected in {"openai", "openai-compatible"}:
        base_url = os.getenv("OPSCOPILOT_BASE_URL", "").strip()
        api_key = os.getenv("OPSCOPILOT_API_KEY", "").strip()
        model = os.getenv("OPSCOPILOT_MODEL", "").strip()
        missing = [name for name, value in (("OPSCOPILOT_BASE_URL", base_url), ("OPSCOPILOT_API_KEY", api_key), ("OPSCOPILOT_MODEL", model)) if not value]
        if missing:
            raise ValueError("在线代理缺少环境变量：" + "、".join(missing))
        try:
            timeout = float(os.getenv("OPSCOPILOT_TIMEOUT", "45"))
            rounds = int(os.getenv("OPSCOPILOT_MAX_TOOL_ROUNDS", "6"))
        except ValueError as exc:
            raise ValueError("OPSCOPILOT_TIMEOUT / OPSCOPILOT_MAX_TOOL_ROUNDS 必须是数字。") from exc
        return OpenAICompatibleAgent(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout=timeout,
            max_tool_rounds=rounds,
        )
    raise ValueError(f"未知代理模式：{mode!r}，可选 demo、claude 或 openai。")


def build_runtime(
    *,
    agent_mode: str = "demo",
    db_dir: str | Path | None = None,
    allowed_chat_ids: Iterable[str] = ("demo-chat",),
    allowed_user_ids: Iterable[str] = ("demo-user",),
    admin_user_ids: Iterable[str] = (),
    rate_limit: int = 12,
    rate_window_seconds: int = 60,
    daily_quota: int = 100,
    session_ttl_seconds: int = 1800,
    max_turns: int = 8,
) -> Runtime:
    world = SyntheticWorld(db_dir=db_dir or os.getenv("OPSCOPILOT_DB_DIR") or DEFAULT_DB_DIR)
    try:
        tools = ToolRegistry(
            [
                SearchLogsTool(world),
                ReadonlySqlTool(world),
                RecentChangesTool(world),
                ServiceHealthTool(world),
            ]
        )
        agent = build_agent(agent_mode, world)
        policy = AccessPolicy(allowed_chat_ids, allowed_user_ids, admin_user_ids)
        access = AccessController(
            policy,
            SlidingWindowLimiter(max_requests=rate_limit, window_seconds=rate_window_seconds),
            DailyQuota(limit=daily_quota),
        )
        audit = AuditLog(redactor=tools.redactor)
        sessions = SessionStore(ttl_seconds=session_ttl_seconds, max_turns=max_turns)
        service = CopilotService(
            agent=agent,
            tools=tools,
            access=access,
            sessions=sessions,
            audit=audit,
        )
        return Runtime(service=service, world=world, tools=tools)
    except Exception:
        world.close()
        raise
