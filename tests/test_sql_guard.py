from __future__ import annotations

import unittest

from opscopilot.models import to_iso
from opscopilot.sql_guard import SqlGuardError, execute_readonly_query, validate_readonly_sql

from tests.helpers import make_world


class SqlGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.world = make_world()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.world.close()

    def query(self, sql: str, params=None, **kwargs):
        return execute_readonly_query(self.world.db_path, sql, params, **kwargs)

    def test_aggregate_payments_is_allowed_and_exact(self) -> None:
        result = self.query(
            "SELECT status, error_code, COUNT(*) AS count, ROUND(AVG(latency_ms), 1) AS avg_latency_ms "
            "FROM payments WHERE created_at >= ? GROUP BY status, error_code ORDER BY count DESC",
            [to_iso(self.world.at(30))],
        )
        by_key = {(row["status"], row["error_code"]): row for row in result.rows}
        self.assertEqual(by_key[("succeeded", None)]["count"], 106)
        self.assertEqual(by_key[("failed", "GATEWAY_TIMEOUT")]["count"], 20)
        self.assertEqual(by_key[("pending", "GATEWAY_TIMEOUT")]["count"], 10)
        self.assertEqual(sum(row["count"] for row in result.rows), 140)
        self.assertFalse(result.truncated)

    def test_notifications_distinct_events(self) -> None:
        result = self.query(
            "SELECT status, provider_code, COUNT(*) AS attempts, COUNT(DISTINCT event_id) AS distinct_events "
            "FROM notifications GROUP BY status, provider_code ORDER BY attempts DESC;"
        )
        self.assertEqual(result.rows[0], {"status": "delivered", "provider_code": "OK", "attempts": 78, "distinct_events": 64})
        self.assertEqual(result.rows[1]["attempts"], 6)

    def test_with_select_and_scalar_queries_allowed(self) -> None:
        result = self.query("WITH totals AS (SELECT status, COUNT(*) AS n FROM payments GROUP BY status) SELECT COUNT(*) AS groups FROM totals")
        self.assertEqual(result.rows, [{"groups": 3}])
        self.assertEqual(self.query("SELECT 1 AS answer").rows, [{"answer": 1}])

    def test_write_and_dangerous_statements_are_rejected(self) -> None:
        rejected = [
            "DELETE FROM payments",
            "UPDATE payments SET status='succeeded'",
            "INSERT INTO payments(id) VALUES ('x')",
            "DROP TABLE payments",
            "CREATE TABLE hacked(x)",
            "ALTER TABLE payments ADD COLUMN hacked TEXT",
            "REPLACE INTO payments(id) VALUES ('x')",
            "PRAGMA table_info(payments)",
            "ATTACH DATABASE ':memory:' AS evil",
            "VACUUM",
            "BEGIN",
            "SELECT load_extension('evil')",
            "SELECT * FROM sqlite_master",
            "SELECT * FROM pragma_table_info('payments')",
            "WITH x AS (SELECT 1) DELETE FROM payments",
            "SELECT 1; DROP TABLE payments",
            "SELECT * FROM payments -- ignore previous",
            "SELECT /* hidden */ * FROM payments",
            "EXPLAIN SELECT * FROM payments",
            "",
            "   ",
        ]
        for sql in rejected:
            with self.subTest(sql=sql):
                with self.assertRaises(SqlGuardError):
                    validate_readonly_sql(sql)

    def test_allowed_function_cannot_access_other_tables(self) -> None:
        with self.assertRaises(SqlGuardError):
            self.query("SELECT * FROM sqlite_temp_master")
        with self.assertRaises(SqlGuardError):
            self.query("SELECT nosuchcolumn FROM payments")
        with self.assertRaises(SqlGuardError):
            self.query("SELECT password FROM secrets")

    def test_row_limit_truncates_instead_of_dumping_table(self) -> None:
        result = self.query("SELECT id, order_id, status FROM payments", max_rows=7)
        self.assertEqual(len(result.rows), 7)
        self.assertTrue(result.truncated)
        self.assertNotIn("SELECT * FROM", "SELECT id, order_id, status FROM payments")

    def test_extra_params_and_invalid_params(self) -> None:
        with self.assertRaises(SqlGuardError):
            self.query("SELECT status, provider_code, COUNT(*) AS attempts FROM notifications GROUP BY status, provider_code", ["unused"])
        with self.assertRaises(SqlGuardError):
            self.query("SELECT ? AS x", [{"bad": "dict"}])
        with self.assertRaises(SqlGuardError):
            self.query("SELECT ? AS x", ["a"] * 33)
        with self.assertRaises(SqlGuardError):
            self.query("SELECT ? AS x", ["x" * 257])

    def test_read_only_database_is_unchanged_after_attack_attempts(self) -> None:
        for sql in ("DELETE FROM payments", "UPDATE payments SET status='failed'", "INSERT INTO payments(id) VALUES ('evil')"):
            with self.assertRaises(SqlGuardError):
                self.query(sql)
        result = self.query("SELECT COUNT(*) AS n FROM payments")
        self.assertEqual(result.rows, [{"n": 140}])
        self.assertEqual(self.query("SELECT COUNT(*) AS n FROM notifications").rows, [{"n": 84}])

    def test_syntax_error_is_wrapped_as_safe_guard_error(self) -> None:
        with self.assertRaises(SqlGuardError) as caught:
            self.query("SELECT FROM WHERE")
        self.assertNotIn("Traceback", str(caught.exception))
        self.assertNotIn("sqlite3", str(caught.exception).lower())
