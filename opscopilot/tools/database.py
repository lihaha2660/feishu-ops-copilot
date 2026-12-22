"""Read-only SQL tool backed by the synthetic SQLite database."""

from __future__ import annotations

from typing import Any

from ..sql_guard import SqlGuardError, execute_readonly_query
from ..world import SyntheticWorld
from .base import Tool, ToolInputError, ToolOutput

_SCHEMA_HINT = (
    "Allowed tables (synthetic data): "
    "payments(id, order_id, channel, status, error_code, latency_ms, attempt, created_at ISO-8601 UTC); "
    "notifications(id, event_id, user_key, channel, status, attempt, provider_code, created_at ISO-8601 UTC). "
    "Only one SELECT or WITH ... SELECT statement is accepted. No comments, PRAGMAs or schema tables. "
    "Use ? placeholders and the params array for timestamp filters. At most 50 rows are returned."
)


class ReadonlySqlTool(Tool):
    name = "query_readonly"
    title = "只读 SQL 取证"
    description = (
        "Run one read-only SELECT over the synthetic operations database to quantify an incident. "
        "Prefer aggregations (GROUP BY / COUNT / AVG) over selecting raw rows. "
        + _SCHEMA_HINT
    )
    parameters = {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "A single SQLite SELECT or WITH ... SELECT statement."},
            "params": {
                "type": "array",
                "items": {"type": ["string", "number", "null"]},
                "maxItems": 32,
                "description": "Optional positional bindings for ? placeholders.",
            },
        },
        "required": ["sql"],
        "additionalProperties": False,
    }

    def __init__(self, world: SyntheticWorld, *, max_rows: int = 50) -> None:
        self.world = world
        self.max_rows = max_rows

    def run(self, arguments: dict[str, Any]) -> ToolOutput:
        sql = arguments.get("sql")
        params = arguments.get("params")
        if self.world.db_path is None:
            raise ToolInputError("演示数据库不可用。")
        try:
            result = execute_readonly_query(self.world.db_path, sql, params, max_rows=self.max_rows)
        except SqlGuardError as exc:
            raise ToolInputError(str(exc)) from None
        suffix = "，结果已按上限截断" if result.truncated else ""
        summary = f"只读查询成功：返回 {len(result.rows)} 行、{len(result.columns)} 列{suffix}。"
        return ToolOutput(
            data={
                "columns": result.columns,
                "rows": result.rows,
                "row_count": len(result.rows),
                "truncated": result.truncated,
            },
            summary=summary,
            row_count=len(result.rows),
        )
