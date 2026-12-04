#!/usr/bin/env python3
"""A live turn's usage limit must hold the offline pass until the reset."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
WARM = ROOT / "all/.local/bin/claude-warm"


def load_warm():
    loader = importlib.machinery.SourceFileLoader("claude_warm_usage_limit_test", str(WARM))
    spec = importlib.util.spec_from_loader("claude_warm_usage_limit_test", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["claude_warm_usage_limit_test"] = module
    loader.exec_module(module)
    return module


warm = load_warm()

# The record Claude wrote on Auryn's seat at 2026-12-03T23:50:42Z, trimmed.
LIMIT_RECORD = {
    "type": "assistant", "isApiErrorMessage": True,
    "error": "rate_limit", "apiError": "usage_limit_reached",
    "message": {"model": "<synthetic>", "role": "assistant", "content": [
        {"type": "text", "text": "You've hit your 5-hour limit · resets 12:20pm "
                                 "(Australia/Melbourne) · out of usage credits"}]},
}


class Seat:
    """Just the state _offline_compact_trigger and _hold_for_usage_limit read."""

    def __init__(self):
        self.cache_idle_seconds = 3300.0
        self.cache_profile = "long"
        self.current_model = "claude-sonnet-5-5"
        self.usage_limit_until = None
        self.usage_limit_turn_pending = False
        self.status = "idle"
        self.current_tokens = None
        self.logged = []

    def _compaction_seat_idle(self):
        return True

    def _offline_idle_age(self):
        return 4000.0  # past the cold boundary: due unless something holds it

    def _guard_log(self, event, **fields):
        self.logged.append((event, fields))

    trigger = warm.Supervisor._offline_compact_trigger
    hold = warm.Supervisor._hold_for_usage_limit


class UsageLimitEntry(unittest.TestCase):
    def test_the_real_limit_record_is_recognised(self):
        self.assertIn("hit your 5-hour limit", warm.usage_limit_entry_text(LIMIT_RECORD))

    def test_ordinary_and_unrelated_error_records_are_not(self):
        ordinary = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "You've hit your 5-hour limit, as you said."}]}}
        self.assertIsNone(warm.usage_limit_entry_text(ordinary))
        other_error = dict(LIMIT_RECORD, message={"content": [
            {"type": "text", "text": "API Error: 500 overloaded"}]})
        self.assertIsNone(warm.usage_limit_entry_text(other_error))
        self.assertIsNone(warm.usage_limit_entry_text({"type": "user", "isApiErrorMessage": True}))
        self.assertIsNone(warm.usage_limit_entry_text(None))


class OfflinePassHold(unittest.TestCase):
    def test_cold_seat_is_due_without_a_hold(self):
        due, reason = Seat().trigger()
        self.assertTrue(due, reason)

    def test_a_live_turn_limit_holds_the_pass_until_the_reset(self):
        seat = Seat()
        seat.hold(LIMIT_RECORD["message"]["content"][0]["text"], turn=True)
        self.assertTrue(seat.usage_limit_turn_pending)
        self.assertEqual(seat.logged[-1][1]["source"], "turn")
        due, reason = seat.trigger()
        self.assertFalse(due)
        self.assertEqual(reason, "usage-limit-turn-wait")

    def test_after_the_reset_the_pass_is_due_again_and_the_mark_clears(self):
        seat = Seat()
        seat.usage_limit_until = warm.now() - 1
        seat.usage_limit_turn_pending = True
        due, reason = seat.trigger()
        self.assertTrue(due, reason)
        self.assertFalse(seat.usage_limit_turn_pending)

    def test_a_compact_limit_keeps_its_old_meaning(self):
        seat = Seat()
        seat.hold(LIMIT_RECORD["message"]["content"][0]["text"])
        self.assertFalse(seat.usage_limit_turn_pending)
        self.assertNotEqual(seat.trigger()[1], "usage-limit-turn-wait")


class TerminalReinstall(unittest.TestCase):
    """A relaunch installs the terminal a second time; it must not raise."""

    def test_installing_the_terminal_twice_keeps_one_stdin_registration(self):
        import os
        import selectors
        read_fd, write_fd = os.pipe()
        stdin = os.fdopen(read_fd)
        seat = types.SimpleNamespace(
            selector=selectors.DefaultSelector(), stdin_flags=None,
            terminal_attributes=None, _debug=lambda message: None, _resize=lambda: None)
        saved = sys.stdin
        sys.stdin = stdin
        try:
            warm.Supervisor._install_terminal(seat)
            warm.Supervisor._install_terminal(seat)  # raised KeyError before the fix
            registered = [key for key in seat.selector.get_map().values() if key.data == "stdin"]
            self.assertEqual(len(registered), 1)
        finally:
            sys.stdin = saved
            seat.selector.close()
            stdin.close()
            os.close(write_fd)


if __name__ == "__main__":
    unittest.main()
