from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest

from opscopilot.mcp_server import MCP_PROTOCOL_VERSIONS, SERVER_NAME, OpsCopilotMCPServer, build_tools, serve_stream
from opscopilot.models import to_iso

from tests.helpers import FIXED_NOW, ROOT, RUNTIME, make_world


class MCPServerProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.world = make_world()
        cls.tools = build_tools(cls.world)
        cls.server = OpsCopilotMCPServer(cls.tools)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.world.close()

    def rpc(self, method, params=None, request_id=1):
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        return self.server.handle(message)

    def test_initialize_negotiates_version_and_advertises_only_tools(self) -> None:
        for version in MCP_PROTOCOL_VERSIONS:
            with self.subTest(version=version):
                response = self.rpc("initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
                self.assertEqual(response["jsonrpc"], "2.0")
                self.assertEqual(response["id"], 1)
                result = response["result"]
                self.assertEqual(result["protocolVersion"], version)
                self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
                self.assertEqual(result["serverInfo"]["name"], "opscopilot-read-only-tools")
                self.assertIn("synthetic", result["instructions"].lower())
        fallback = self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(fallback["protocolVersion"], MCP_PROTOCOL_VERSIONS[-1])
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.rpc("ping")["result"], {})
        self.assertEqual(SERVER_NAME, "opscopilot")

    def test_tools_list_exposes_read_only_annotations_and_input_schemas(self) -> None:
        listed = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["search_logs", "query_readonly", "recent_changes", "get_service_health"])
        for tool in listed:
            self.assertIn("description", tool)
            self.assertIn("inputSchema", tool)
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])
            self.assertTrue(tool["inputSchema"].get("properties"))

    def test_tool_call_returns_redacted_model_content(self) -> None:
        response = self.rpc("tools/call", {"name": "search_logs", "arguments": {"service": "payment-worker"}}, request_id="call-1")
        result = response["result"]
        self.assertEqual(response["id"], "call-1")
        self.assertFalse(result["isError"])
        self.assertEqual(result["content"][0]["type"], "text")
        payload = json.loads(result["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["redactions"], 3)
        self.assertNotIn("DemoOnly!2026", result["content"][0]["text"])
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", result["content"][0]["text"])
        self.assertIn("[REDACTED:credential]", result["content"][0]["text"])
        self.assertIn("76 条日志", payload["summary"])

    def test_sql_tool_is_still_read_only_over_mcp(self) -> None:
        allowed = self.rpc("tools/call", {"name": "query_readonly", "arguments": {"sql": "SELECT COUNT(*) AS n FROM payments"}})
        self.assertFalse(allowed["result"]["isError"])
        payload = json.loads(allowed["result"]["content"][0]["text"])
        self.assertEqual(payload["data"]["rows"], [{"n": 140}])
        blocked = self.rpc("tools/call", {"name": "query_readonly", "arguments": {"sql": "DELETE FROM payments"}})
        self.assertTrue(blocked["result"]["isError"])
        denied = json.loads(blocked["result"]["content"][0]["text"])
        self.assertFalse(denied["ok"])
        self.assertIn("SELECT", denied["error"])
        self.assertEqual(self.tools.execute("query_readonly", {"sql": "SELECT COUNT(*) AS n FROM payments"}).data["rows"], [{"n": 140}])
        unknown = self.rpc("tools/call", {"name": "drop_database", "arguments": {}})
        self.assertTrue(unknown["result"]["isError"])

    def test_jsonrpc_errors_are_protocol_safe(self) -> None:
        self.assertEqual(self.rpc("no/such/method")["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/call", {"name": ""})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {"name": "search_logs", "arguments": []})["error"]["code"], -32602)
        self.assertEqual(self.rpc("tools/call", {"arguments": {}})["error"]["code"], -32602)
        invalid = self.server.handle({"id": 7, "method": "ping"})
        self.assertEqual(invalid["error"]["code"], -32600)
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}))

    def test_ndjson_stdio_loop_ignores_notifications_and_bad_lines(self) -> None:
        incoming = "\n".join(
            [
                "",
                "not json",
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_service_health", "arguments": {}}}),
            ]
        ) + "\n"
        stdout = io.StringIO()
        serve_stream(self.server, io.StringIO(incoming), stdout)
        responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(responses), 4)
        self.assertIsNone(responses[0]["id"])
        self.assertEqual(responses[0]["error"]["code"], -32700)
        self.assertEqual([item["id"] for item in responses[1:]], [1, 2, 3])
        self.assertEqual(len(responses[2]["result"]["tools"]), 4)
        self.assertIn("共巡检4个服务", "".join(responses[3]["result"]["content"][0]["text"].split()))

    def test_real_stdio_subprocess_round_trip(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "unittest", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "query_readonly", "arguments": {"sql": "SELECT COUNT(*) AS n FROM notifications"}}},
        ]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        process = subprocess.Popen(
            [sys.executable, "-m", "opscopilot.mcp_server", "--now", to_iso(FIXED_NOW), "--db-dir", str(RUNTIME / "mcp-stdio")],
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        try:
            out, err = process.communicate("\n".join(json.dumps(item) for item in requests) + "\n", timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            self.fail("MCP stdio subprocess did not finish")
        self.assertEqual(process.returncode, 0, err[:500])
        responses = [json.loads(line) for line in out.splitlines() if line.strip()]
        self.assertEqual([item["id"] for item in responses], [1, 2, 3])
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-06-18")
        names = [tool["name"] for tool in responses[1]["result"]["tools"]]
        self.assertEqual(names, ["search_logs", "query_readonly", "recent_changes", "get_service_health"])
        payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(payload["data"]["rows"], [{"n": 84}])
