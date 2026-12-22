from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from opscopilot.agents import DemoAgent
from opscopilot.copilot import CopilotService
from opscopilot.policy import AccessController, AccessPolicy, DailyQuota, SlidingWindowLimiter
from opscopilot.tools import RecentChangesTool, ReadonlySqlTool, SearchLogsTool, ServiceHealthTool, ToolRegistry
from opscopilot.world import SyntheticWorld

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".opscopilot-runtime" / "tests"
FIXED_NOW = datetime(2026, 1, 15, 8, 0, 0, tzinfo=timezone.utc)


def make_world() -> SyntheticWorld:
    return SyntheticWorld(FIXED_NOW, db_dir=RUNTIME)


def make_tools(world: SyntheticWorld) -> ToolRegistry:
    return ToolRegistry(
        [
            SearchLogsTool(world),
            ReadonlySqlTool(world),
            RecentChangesTool(world),
            ServiceHealthTool(world),
        ]
    )


def make_service(agent=None, world=None, *, rate_limit: int = 100, daily_quota: int = 1000) -> tuple[CopilotService, SyntheticWorld]:
    world = world or make_world()
    tools = make_tools(world)
    access = AccessController(
        AccessPolicy(["demo-chat", "second-chat"], ["demo-user", "second-user"], ["demo-user"]),
        SlidingWindowLimiter(max_requests=rate_limit, window_seconds=60),
        DailyQuota(limit=daily_quota),
    )
    service = CopilotService(agent=agent or DemoAgent(world), tools=tools, access=access)
    return service, world
