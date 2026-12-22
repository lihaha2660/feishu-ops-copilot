from __future__ import annotations

import unittest

from opscopilot.redaction import Redactor


class RedactorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.redactor = Redactor()

    def test_synthetic_log_line_removes_all_fake_credentials(self) -> None:
        raw = (
            "endpoint=https://svc-demo:demo-pass-9f3k@gateway.demo.invalid/v1 "
            "password=DemoOnly!2026 Authorization: Bearer "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZW1vIn0.abcdef123456"
        )
        result = self.redactor.redact(raw)
        for forbidden in ("demo-pass-9f3k", "DemoOnly!2026", "eyJhbGci"):
            self.assertNotIn(forbidden, result.text)
        self.assertIn("https://[REDACTED:credentials]@gateway.demo.invalid/v1", result.text)
        self.assertIn("password=[REDACTED:credential]", result.text)
        self.assertIn("Bearer [REDACTED:token]", result.text)
        self.assertEqual(result.total, 3, result.findings)
        self.assertEqual({item.category for item in result.findings}, {"url_credentials", "credential", "bearer"})

    def test_json_style_and_nested_dictionary_values(self) -> None:
        raw = '{"app_secret":"Abc123RealLooking","username":"ops","note":"token expired"}'
        result = self.redactor.redact(raw)
        self.assertNotIn("Abc123RealLooking", result.text)
        self.assertIn('"app_secret":"[REDACTED:credential]"', result.text)
        self.assertIn('"note":"token expired"', result.text)
        cleaned, findings = self.redactor.redact_data(
            {"ok": True, "rows": [{"user": "ops", "password": 123456, "note": "mail alice@example.com"}]}
        )
        self.assertEqual(cleaned["rows"][0]["password"], "[REDACTED:credential]")
        self.assertEqual(cleaned["rows"][0]["note"], "mail a***@example.com")
        self.assertEqual(cleaned["rows"][0]["user"], "ops")
        self.assertGreaterEqual(sum(item.count for item in findings), 2)

    def test_private_key_jwt_provider_keys_and_private_ip(self) -> None:
        pem = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAAbbbbCCCC\n-----END OPENSSH PRIVATE KEY-----"
        self.assertEqual(self.redactor.redact(pem).text, "[REDACTED:private-key]")
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZW1vIn0.abcdef123456"
        self.assertEqual(self.redactor.redact(f"jwt={jwt}").findings[0].category, "jwt")
        self.assertNotIn("sk-", self.redactor.redact("key sk-1234567890abcdefghijklmnop").text)
        private = self.redactor.redact("host 10.24.5.18 port 5432 and 192.168.1.20")
        self.assertNotIn("10.24.5.18", private.text)
        self.assertNotIn("192.168.1.20", private.text)
        public = self.redactor.redact("public DNS 8.8.8.8 and version 10.24.5")
        self.assertIn("8.8.8.8", public.text)
        self.assertIn("10.24.5", public.text)

    def test_placeholders_and_already_redacted_are_idempotent(self) -> None:
        text = "password=[REDACTED:credential] token=null secret="
        first = self.redactor.redact(text)
        self.assertEqual(first.text, text)
        self.assertEqual(first.total, 0)
        once = self.redactor.redact("password=RealSecret123").text
        twice = self.redactor.redact(once)
        self.assertEqual(once, twice.text)
        self.assertEqual(twice.total, 0)

    def test_email_masking_can_be_disabled(self) -> None:
        redactor = Redactor(mask_emails=False, mask_private_ips=False)
        self.assertEqual(redactor.redact("alice@example.com 10.1.2.3").text, "alice@example.com 10.1.2.3")
