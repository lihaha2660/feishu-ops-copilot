from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from opscopilot.agents import ClaudeCliAgent, DemoAgent, OpenAICompatibleAgent
from opscopilot.models import to_iso
from opscopilot.runtime import build_agent, load_dotenv, split_csv

from tests.helpers import RUNTIME, make_world


class RuntimeConfigurationTests(unittest.TestCase):
    def test_split_csv_trims_and_drops_empty_items(self) -> None:
        self.assertEqual(split_csv(" oc_a, ou_b ,, oc_c "), ["oc_a", "ou_b", "oc_c"])
        self.assertEqual(split_csv(None), [])
        self.assertEqual(split_csv(""), [])

    def test_load_dotenv_supports_quotes_export_and_never_overrides(self) -> None:
        RUNTIME.mkdir(parents=True, exist_ok=True)
        path = RUNTIME / "dotenv-fixture.env"
        path.write_text(
            "\n".join(
                [
                    "# comment",
                    "EXISTING=file-value",
                    "export OPSCOPILOT_AGENT=openai",
                    'QUOTED="hello world"',
                    "SINGLE='single value'",
                    "EMPTY=",
                    "not a valid line",
                ]
            ),
            encoding="utf-8",
        )
        try:
            with patch.dict(os.environ, {"EXISTING": "real-value"}, clear=True):
                self.assertTrue(load_dotenv(path))
                self.assertEqual(os.environ["EXISTING"], "real-value")
                self.assertEqual(os.environ["OPSCOPILOT_AGENT"], "openai")
                self.assertEqual(os.environ["QUOTED"], "hello world")
                self.assertEqual(os.environ["SINGLE"], "single value")
                self.assertEqual(os.environ["EMPTY"], "")
                self.assertFalse(load_dotenv(RUNTIME / "missing.env"))
        finally:
            path.unlink(missing_ok=True)

    def test_build_agent_demo_online_and_validation(self) -> None:
        world = make_world()
        try:
            self.assertIsInstance(build_agent("demo", world), DemoAgent)
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError) as missing:
                    build_agent("openai", world)
                self.assertIn("OPSCOPILOT_BASE_URL", str(missing.exception))
                self.assertIn("OPSCOPILOT_API_KEY", str(missing.exception))
            with patch.dict(
                os.environ,
                {
                    "OPSCOPILOT_BASE_URL": "https://gateway.example.invalid/v1",
                    "OPSCOPILOT_API_KEY": "test-key",
                    "OPSCOPILOT_MODEL": "tool-model",
                    "OPSCOPILOT_TIMEOUT": "12.5",
                    "OPSCOPILOT_MAX_TOOL_ROUNDS": "3",
                },
                clear=True,
            ):
                agent = build_agent("openai", world)
                self.assertIsInstance(agent, OpenAICompatibleAgent)
                self.assertEqual(agent.endpoint, "https://gateway.example.invalid/v1/chat/completions")
                self.assertEqual(agent.model, "tool-model")
                self.assertEqual(agent.max_tool_rounds, 3)
            with patch.dict(os.environ, {}, clear=True):
                claude = build_agent("claude", world)
                self.assertIsInstance(claude, ClaudeCliAgent)
                self.assertIn("claude", Path(claude.executable).name.lower())
                self.assertIsNone(claude.model)
                self.assertEqual(claude.timeout_seconds, 120.0)
                self.assertEqual(claude.world_now, to_iso(world.now))
                self.assertEqual(claude.world_db_dir, str(world.db_path.parent.parent))
            with patch.dict(
                os.environ,
                {
                    "OPSCOPILOT_CLAUDE_BIN": "C:/Tools/claude custom.cmd",
                    "OPSCOPILOT_CLAUDE_MODEL": "claude-configured-model",
                    "OPSCOPILOT_CLAUDE_TIMEOUT": "77.5",
                },
                clear=True,
            ):
                claude = build_agent("claude-code", world)
                self.assertEqual(claude.executable, "C:/Tools/claude custom.cmd")
                self.assertEqual(claude.model, "claude-configured-model")
                self.assertEqual(claude.timeout_seconds, 77.5)
            for bad_timeout in ("not-a-number", "0", "-5"):
                with patch.dict(os.environ, {"OPSCOPILOT_CLAUDE_TIMEOUT": bad_timeout}, clear=True):
                    with self.assertRaises(ValueError):
                        build_agent("claude", world)
            with self.assertRaises(ValueError):
                build_agent("unknown-backend", world)
        finally:
            world.close()
