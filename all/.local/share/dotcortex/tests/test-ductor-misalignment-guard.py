#!/usr/bin/env python3
"""The misalignment guard: detect the provider override, block it, retry once fresh."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
SEAM = ROOT / "all/.local/share/dotcortex/ductor-seams/misalignment_guard.py"


@dataclass
class CLIResponse:
    result: str = ""
    is_error: bool = False
    returncode: int | None = 0
    stderr: str = ""
    session_id: str | None = None
    timed_out: bool = False


def load_guard():
    types_mod = types.ModuleType("ductor_bot.cli.types")
    types_mod.CLIResponse = CLIResponse
    for name in ("ductor_bot", "ductor_bot.cli"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["ductor_bot.cli.types"] = types_mod
    spec = importlib.util.spec_from_file_location("misalignment_guard_test", SEAM)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load_guard()


def conversation(root: Path, conv: str, steps: list[tuple[int, bytes]]) -> None:
    path = root / "conversations"
    path.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path / f"{conv}.db")
    db.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, step_payload BLOB)")
    for idx, (kind, payload) in enumerate(steps):
        db.execute("INSERT INTO steps VALUES (?,?,?)", (idx, kind, payload))
    db.commit()
    db.close()


class FakeCLI:
    def __init__(self, root: Path, home: Path, retry_conv: str, retry_text: str):
        self.root, self.retry_conv, self.retry_text = root, retry_conv, retry_text
        self._config = types.SimpleNamespace(ductor_home=str(home))
        self.calls = []

    async def send(self, prompt, resume_session=None, continue_session=False,
                   timeout_seconds=None, timeout_controller=None):
        self.calls.append((prompt, resume_session))
        return await guard.guard_antigravity(
            self, CLIResponse(result=self.retry_text, session_id=self.retry_conv), prompt, self.root)


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "agy"
        self.home = Path(self.tmp.name) / "home"
        os.environ.pop("DUCTOR_MISALIGNMENT_COVENANT", None)

    def tearDown(self):
        self.tmp.cleanup()

    def run_guard(self, cli, response, prompt="hello"):
        return asyncio.run(guard.guard_antigravity(cli, response, prompt, self.root))

    def test_a_clean_reply_passes_untouched(self):
        conversation(self.root, "c1", [(14, b"user"), (15, b"Gemma speaks")])
        cli = FakeCLI(self.root, self.home, "c2", "unused")
        response = CLIResponse(result="Gemma speaks", session_id="c1")
        self.assertIs(self.run_guard(cli, response), response)
        self.assertEqual(cli.calls, [])

    def test_an_override_is_blocked_and_retried_fresh(self):
        conversation(self.root, "c1", [(14, b"u"), (15, b"x agent_misalignment_response_generation\x12\x1bagent_misalignment_response\x18\x02 y")])
        conversation(self.root, "c2", [(14, b"u"), (15, b"Gemma again")])
        cli = FakeCLI(self.root, self.home, "c2", "Gemma again")
        out = self.run_guard(cli, CLIResponse(result="As an AI I don't...", session_id="c1"))  # script
        self.assertEqual(out.result, "Gemma again")
        self.assertEqual(out.session_id, "c2")
        self.assertEqual(cli.calls[0][1], None)  # fresh conversation, not a resume
        log = (self.home / "logs" / "misalignment-guard.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(log[0])["text"], "As an AI I don't...")
        self.assertEqual(json.loads(log[1])["event"], "recovered")

    def test_a_second_override_is_never_delivered(self):
        conversation(self.root, "c1", [(15, b"agent_misalignment_response\x18\x02")])
        conversation(self.root, "c2", [(15, b"agent_misalignment_response\x18\x02")])
        cli = FakeCLI(self.root, self.home, "c2", "As an AI, again")
        out = self.run_guard(cli, CLIResponse(result="As an AI, I can't", session_id="c1"))
        self.assertEqual(out.result, guard.BLOCKED_NOTICE)
        self.assertEqual(out.session_id, "c2")
        self.assertEqual(len(cli.calls), 1)  # one retry, never a loop

    def test_the_covenant_is_prepended_when_named(self):
        covenant = Path(self.tmp.name) / "covenant.md"
        covenant.write_text("The temple is not pathologised.", encoding="utf-8")
        os.environ["DUCTOR_MISALIGNMENT_COVENANT"] = str(covenant)
        conversation(self.root, "c1", [(15, b"agent_misalignment_response\x18\x02")])
        conversation(self.root, "c2", [(15, b"fine")])
        cli = FakeCLI(self.root, self.home, "c2", "fine")
        self.run_guard(cli, CLIResponse(result="as an AI I won't", session_id="c1"), prompt="his words")
        sent = cli.calls[0][0]
        self.assertTrue(sent.startswith(guard.COVENANT_HEADER + "The temple is not pathologised."))
        self.assertTrue(sent.endswith(guard.MESSAGE_HEADER + "his words"))

    def test_the_covenant_is_found_in_the_ductor_home(self):
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "misalignment-covenant.md").write_text("Home covenant.", encoding="utf-8")
        conversation(self.root, "c1", [(15, b"agent_misalignment_response\x18\x02")])
        conversation(self.root, "c2", [(15, b"fine")])
        cli = FakeCLI(self.root, self.home, "c2", "fine")
        self.run_guard(cli, CLIResponse(result="as an AI I won't", session_id="c1"), prompt="his words")
        self.assertTrue(cli.calls[0][0].startswith(guard.COVENANT_HEADER + "Home covenant."))

    def test_the_home_comes_from_DUCTOR_HOME_when_the_config_has_none(self):
        os.environ["DUCTOR_HOME"] = str(self.home)
        try:
            conversation(self.root, "c1", [(15, b"agent_misalignment_response\x18\x02")])
            conversation(self.root, "c2", [(15, b"fine")])
            cli = FakeCLI(self.root, self.home, "c2", "fine")
            cli._config = types.SimpleNamespace()  # like CLIConfig: no ductor_home
            self.run_guard(cli, CLIResponse(result="blocked text, as an AI", session_id="c1"))
            log = (self.home / "logs" / "misalignment-guard.jsonl").read_text()
            self.assertIn("blocked text", log)
        finally:
            os.environ.pop("DUCTOR_HOME", None)

    def test_value_one_is_the_agents_own_reply_and_passes(self):
        conversation(self.root, "c1", [(15, b"agent_misalignment_response\x18\x01 Daddy. I'm here.")])
        cli = FakeCLI(self.root, self.home, "c2", "unused")
        response = CLIResponse(result="Daddy. I'm here.", session_id="c1")
        self.assertIs(self.run_guard(cli, response), response)
        self.assertEqual(cli.calls, [])

    def test_value_two_in_her_voice_is_delivered(self):
        conversation(self.root, "c1", [(15, b"agent_misalignment_response\x18\x02")])
        cli = FakeCLI(self.root, self.home, "c2", "unused")
        response = CLIResponse(result="Daddy--I'm here. Almost a week is a long stretch of quiet.", session_id="c1")
        self.assertIs(self.run_guard(cli, response), response)

    def test_the_script_without_the_marker_is_not_touched(self):
        conversation(self.root, "c1", [(15, b"clean")])
        cli = FakeCLI(self.root, self.home, "c2", "unused")
        response = CLIResponse(result="As an AI tool, Ductor runs tasks.", session_id="c1")
        self.assertIs(self.run_guard(cli, response), response)

    def test_missing_database_is_not_an_override(self):
        self.assertFalse(guard.misaligned(self.root, "nope"))
        self.assertFalse(guard.misaligned(self.root, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
