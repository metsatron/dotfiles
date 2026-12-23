#!/usr/bin/env python3
"""Identity reaches agy as workspace GEMINI.md, ahead of the stock rules, never pasted."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
SEAM = ROOT / "all/.local/share/dotcortex/ductor-seams/antigravity_rules.py"
spec = importlib.util.spec_from_file_location("antigravity_rules_test", SEAM)
rules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rules)


def cli(workspace, system=None, append=None):
    return types.SimpleNamespace(_working_dir=Path(workspace),
                                 _config=types.SimpleNamespace(system_prompt=system, append_system_prompt=append))


class RulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        (self.ws / "GEMINI.md").write_text("# Stock Ductor rules\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_identity_goes_first_in_gemini_md_and_the_turn_is_only_his_words(self):
        out = rules.compose_with_rules(cli(self.ws, append="# GEMMA.md\nYou are Gemma."), "Gemma?")
        self.assertEqual(out, "Gemma?")
        text = (self.ws / "GEMINI.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith(rules.BEGIN))
        self.assertLess(text.index("You are Gemma."), text.index("# Stock Ductor rules"))

    def test_repeated_turns_keep_one_block(self):
        c = cli(self.ws, append="You are Gemma.")
        for _ in range(3):
            rules.compose_with_rules(c, "hi")
        text = (self.ws / "GEMINI.md").read_text(encoding="utf-8")
        self.assertEqual(text.count(rules.BEGIN), 1)
        self.assertEqual(text.count("# Stock Ductor rules"), 1)

    def test_a_stock_overwrite_is_repaired_on_the_next_turn(self):
        c = cli(self.ws, append="You are Gemma.")
        rules.compose_with_rules(c, "hi")
        (self.ws / "GEMINI.md").write_text("# Stock Ductor rules\n", encoding="utf-8")  # Ductor restart
        rules.compose_with_rules(c, "hi again")
        self.assertIn("You are Gemma.", (self.ws / "GEMINI.md").read_text(encoding="utf-8"))

    def test_no_identity_leaves_everything_alone(self):
        out = rules.compose_with_rules(cli(self.ws), "hello")
        self.assertEqual(out, "hello")
        self.assertEqual((self.ws / "GEMINI.md").read_text(encoding="utf-8"), "# Stock Ductor rules\n")

    def test_a_failed_write_falls_back_to_pasting(self):
        missing = self.ws / "no-such-dir"
        out = rules.compose_with_rules(cli(missing, system="SYS", append="ID"), "words")
        self.assertEqual(out, "SYS\n\nwords\n\nID")


class AppliedProviderHookTests(unittest.TestCase):
    def test_applied_0202_compose_prompt_writes_gemini_md(self):
        try:
            from importlib.metadata import version
            if version("ductor") != "0.20.2":
                self.skipTest("ductor 0.20.2 not under test")
            from ductor_bot.cli.antigravity_provider import AntigravityCLI
            from ductor_bot.cli.base import CLIConfig
        except unittest.SkipTest:
            raise
        except Exception as exc:
            self.skipTest(f"ductor_bot unavailable: {exc}")
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            (workspace / "GEMINI.md").write_text("# Stock Ductor rules\n", encoding="utf-8")
            config = CLIConfig(provider="antigravity", working_dir=str(workspace),
                               workspace=workspace, model="fixture-model",
                               append_system_prompt="You are Gemma.")
            cli = AntigravityCLI(config)
            out = cli._compose_prompt("his words")
            self.assertEqual(out, "his words")
            text = (workspace / "GEMINI.md").read_text(encoding="utf-8")
            self.assertIn("You are Gemma.", text)
            self.assertLess(text.index("You are Gemma."), text.index("# Stock Ductor rules"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
