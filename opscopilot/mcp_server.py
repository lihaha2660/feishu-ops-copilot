"""Standard-library MCP stdio server exposing OpsCopilot's read-only tools.

Claude Code (or any MCP client) can launch this module as a child process and
call ``search_logs`` / ``query_readonly`` / ``recent_changes`` /
``get_service_health``. The wire format is newline-delimited JSON-RPC 2.0 as
required by the MCP stdio transport. stdout is reserved for protocol messages.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, TextIO

from . import __version__
from .tools import RecentChangesTool, ReadonlySqlTool, SearchLogsTool, ServiceHealthTool, ToolRegistry
from .world import SyntheticWorld

SERVER_NAME = "opscopilot"
MCP_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


class OpsCopilotMCPServer:
    def __init__(self, tools: ToolRegistry) -> None:
        self.tools = tools

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    @staticmethod
    def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _initialize(self, params: Any) -> dict[str, Any]:
        requested = str(params.get("protocolVersion") or "") if isinstance(params, dict) else ""
        version = requested if requested in MCP_PROTOCOL_VERSIONS else MCP_PROTOCOL_VERSIONS[-1]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "opscopilot-read-only-tools", "version": __version__},
            "instructions": (
                "Read-only tools over a fully synthetic incident world. "
                "Tool results are redacted before they leave this process."
            ),
        }

    def _list_tools(self) -> dict[str, Any]:
        listed = []
        for name in self.tools.names:
            tool = self.tools.get(name)
            listed.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.parameters,
                    "annotations": {
                        "title": tool.title,
                        "readOnlyHint": True,
                        "destructiveHint": False,
                        "idempotentHint": True,
                        "openWorldHint": False,
                    },
                }
            )
        return {"tools": listed}

    def _call_tool(self, params: Any) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise ValueError("tools/call params must be an object")
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(name, str) or not name:
            raise ValueError("tools/call requires a tool name")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValueError("tools/call arguments must be an object")
        result = self.tools.execute(name, arguments)
        response: dict[str, Any] = {
            "content": [{"type": "text", "text": result.model_content()}],
            "isError": not result.ok,
        }
        return response

    def handle(self, message: Any) -> dict[str, Any] | None:
        """Handle one decoded JSON-RPC message; notifications return ``None``."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")
        method = message.get("method")
        has_id = "id" in message
        request_id = message.get("id")
        if not isinstance(method, str):
            if not has_id:
                return None
            return self._error(request_id, -32600, "Invalid Request")
        if not has_id:
            # initialized, cancelled, progress, roots/list_changed, ...
            return None
        try:
            if method == "initialize":
                return self._result(request_id, self._initialize(message.get("params")))
            if method == "ping":
                return self._result(request_id, {})
            if method == "tools/list":
                return self._result(request_id, self._list_tools())
            if method == "tools/call":
                return self._result(request_id, self._call_tool(message.get("params")))
            return self._error(request_id, -32601, "Method not found")
        except ValueError as exc:
            return self._error(request_id, -32602, str(exc))
        except Exception as exc:
            return self._error(request_id, -32603, f"Internal error ({type(exc).__name__})")


def serve_stream(server: OpsCopilotMCPServer, stdin: TextIO, stdout: TextIO) -> None:
    """Process newline-delimited JSON-RPC until EOF."""
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            response: dict[str, Any] | None = server._error(None, -32700, "Parse error")
        else:
            response = server.handle(message)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            stdout.flush()


def build_tools(world: SyntheticWorld) -> ToolRegistry:
    return ToolRegistry(
        [
            SearchLogsTool(world),
            ReadonlySqlTool(world),
            RecentChangesTool(world),
            ServiceHealthTool(world),
        ]
    )


def _parse_world_now(value: str | None) -> datetime | None:
    if not value or not value.strip():
        return None
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="strict")  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="OpsCopilot read-only MCP stdio server")
    parser.add_argument("--now", help="Optional fixed UTC ISO timestamp for a deterministic synthetic world")
    parser.add_argument("--db-dir", help="Writable directory for the synthetic SQLite file")
    args = parser.parse_args(argv)
    env_now = os.getenv("OPSCOPILOT_WORLD_NOW")
    now = _parse_world_now(args.now or env_now)
    db_dir = args.db_dir or os.getenv("OPSCOPILOT_DB_DIR") or ".opscopilot-runtime"
    world = SyntheticWorld(now=now, db_dir=db_dir)
    try:
        registry = build_tools(world)
        serve_stream(OpsCopilotMCPServer(registry), sys.stdin, sys.stdout)
    finally:
        world.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
