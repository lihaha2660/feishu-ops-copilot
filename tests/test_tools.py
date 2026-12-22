from __future__ import annotations

import json
import unittest

from opscopilot.models import to_iso
from opscopilot.tools import ToolInputError, ToolRegistry

from tests.helpers import make_tools, make_world


class ToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.world = make_world()
        cls.tools = make_tools(cls.world)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.world.close()

    def test_search_logs_summary_and_redaction(self) -> None:
        result = self.tools.execute("search_logs", {"service": "payment-worker"})
        self.assertTrue(result.ok)
        self.assertEqual(result.row_count, 76)
        self.assertEqual(result.redactions, 3)
        self.assertEqual(result.data["levels"], {"ERROR": 31, "WARN": 22, "INFO": 22, "DEBUG": 1})
        self.assertEqual(result.data["top_error_codes"][0], {"code": "GATEWAY_TIMEOUT", "count": 45})
        serialized = json.dumps(result.data, ensure_ascii=False)
        for fake_secret in ("DemoOnly!2026", "demo-pass-9f3k", "eyJhbGciOiJIUzI1NiJ9"):
            self.assertNotIn(fake_secret, serialized)
        self.assertIn("[REDACTED:credential]", serialized)
        self.assertIn("[REDACTED:token]", serialized)
        self.assertIn("76 条日志", result.summary)
        self.assertIn("ERROR 31", result.summary)
        # Tool never mutates the synthetic source, only the model-facing copy.
        self.assertTrue(any("DemoOnly!2026" in record.message for record in self.world.logs))

    def test_search_logs_filters(self) -> None:
        error_only = self.tools.execute("search_logs", {"service": "notification-worker", "level": "ERROR"})
        self.assertEqual(error_only.row_count, 6)
        self.assertEqual(error_only.data["top_error_codes"], [{"code": "RATE_LIMITED", "count": 6}])
        duplicate = self.tools.execute("search_logs", {"service": "notification-worker", "keyword": "duplicate notification"})
        self.assertEqual(duplicate.row_count, 14)
        self.assertTrue(all(sample["level"] == "WARN" for sample in duplicate.data["samples_newest_first"]))
        recent = self.tools.execute("search_logs", {"service": "payment-worker", "window_minutes": 2})
        self.assertLess(recent.row_count, 10)
        none = self.tools.execute("search_logs", {"service": "order-api", "keyword": "timeout"})
        self.assertTrue(none.ok)
        self.assertEqual(none.row_count, 0)

    def test_tool_validation_returns_safe_error_results(self) -> None:
        cases = [
            ("search_logs", {"service": "unknown"}),
            ("search_logs", {"service": "payment-worker", "window_minutes": 0}),
            ("search_logs", {"service": "payment-worker", "limit": 99}),
            ("search_logs", {"service": "payment-worker", "level": "TRACE"}),
            ("recent_changes", {"service": "payment-worker", "window_hours": 0}),
            ("get_service_health", {"service": "nope"}),
            ("query_readonly", {"sql": "DELETE FROM payments"}),
            ("not_a_tool", {}),
        ]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                result = self.tools.execute(name, args)
                self.assertFalse(result.ok)
                self.assertTrue(result.error)
                if name == "not_a_tool":
                    self.assertEqual(result.summary, "请求了不存在的工具。")
                else:
                    self.assertEqual(result.summary, result.error)
                self.assertNotIn("Traceback", result.model_content())

    def test_readonly_sql_tool_wraps_guard(self) -> None:
        result = self.tools.execute(
            "query_readonly",
            {
                "sql": "SELECT status, COUNT(*) AS count FROM payments WHERE created_at >= ? GROUP BY status ORDER BY count DESC",
                "params": [to_iso(self.world.at(30))],
            },
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.data["row_count"], 3)
        self.assertEqual(result.row_count, 3)
        self.assertEqual(sum(row["count"] for row in result.data["rows"]), 140)
        denied = self.tools.execute("query_readonly", {"sql": "UPDATE payments SET status='failed'"})
        self.assertFalse(denied.ok)
        self.assertIn("SELECT", denied.error or "")

    def test_recent_changes(self) -> None:
        result = self.tools.execute("recent_changes", {"service": "payment-worker", "window_hours": 24})
        self.assertTrue(result.ok)
        self.assertEqual(result.row_count, 1)
        release = result.data["releases"][0]
        self.assertEqual(release["version"], "v2.8.1")
        self.assertEqual(release["minutes_ago"], 41.0)
        self.assertIn("callback_timeout_ms: 2500 -> 900", release["changes"])
        none = self.tools.execute("recent_changes", {"service": "order-api", "window_hours": 1})
        self.assertEqual(none.row_count, 0)
        self.assertIn("没有发布记录", none.summary)

    def test_health_single_and_fleet(self) -> None:
        single = self.tools.execute("get_service_health", {"service": "notification-worker"})
        self.assertTrue(single.ok)
        self.assertEqual(single.data["services"][0]["status"], "degraded")
        self.assertEqual(single.row_count, 1)
        all_services = self.tools.execute("get_service_health", {})
        self.assertEqual(all_services.row_count, 4)
        statuses = {item["service"]: item["status"] for item in all_services.data["services"]}
        self.assertEqual(statuses, {"checkout-api": "degraded", "notification-worker": "degraded", "order-api": "healthy", "payment-worker": "critical"})
        self.assertIn("3 个异常、1 个健康", all_services.summary)

    def test_registry_schema_contains_all_tools(self) -> None:
        schemas = self.tools.schemas()
        self.assertEqual([item["function"]["name"] for item in schemas], ["search_logs", "query_readonly", "recent_changes", "get_service_health"])
        self.assertIn("payments", self.tools.describe())
        with self.assertRaises(ToolInputError):
            self.tools.get("nope")

    def test_registry_redacts_mapping_keys_and_arguments(self) -> None:
        from opscopilot.tools.base import Tool, ToolOutput

        class LeakyTool(Tool):
            name = "leaky"
            title = "test"
            description = "test"
            parameters = {"type": "object"}

            def run(self, arguments):
                return ToolOutput({"password": "hunter2-real", "token": "abc", "note": "contact bob@example.com"}, "done")

        registry = ToolRegistry([LeakyTool()])
        result = registry.execute("leaky", {"api_key": "secret-value", "service": "x"})
        self.assertTrue(result.ok)
        self.assertNotIn("hunter2-real", result.model_content())
        self.assertNotIn("secret-value", json.dumps(result.arguments))
        self.assertEqual(result.data["password"], "[REDACTED:credential]")
        self.assertEqual(result.data["note"], "contact b***@example.com")
        self.assertGreaterEqual(result.redactions, 3)
