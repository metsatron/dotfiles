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
        self.idle_anchor = warm.now() - 4000
        self.enabled = self.dirty = True
        self.compacting = self.recovery_pending = False
        self.transcript_quiescence_deadline = None
        self.session_id = "synthetic"
        self.completed_turn_epoch = 0
        self.logged = []

    def _compaction_seat_idle(self):
        return True

    def _offline_idle_age(self):
        return max(0.0, warm.now() - self.idle_anchor)

    def _guard_log(self, event, **fields):
        self.logged.append((event, fields))

    def _idle_anchor(self):
        return self.idle_anchor

    _main_idle_deadline = warm.Supervisor._main_idle_deadline
    _idle_compaction_epoch = warm.Supervisor._idle_compaction_epoch
    _rearm_main_idle_wait = warm.Supervisor._rearm_main_idle_wait
    trigger = warm.Supervisor._offline_compact_trigger
    hold = warm.Supervisor._hold_for_usage_limit
    rearm_usage_wait = warm.Supervisor._rearm_usage_limit_wait

    def _guard_offline(self, event, **fields):
        self.logged.append((event, fields))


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

    def test_a_live_turn_limit_never_holds_the_offline_pass(self):
        seat = Seat()
        seat.idle_anchor = warm.now() - 50
        seat.hold(LIMIT_RECORD["message"]["content"][0]["text"], turn=True)
        self.assertTrue(seat.usage_limit_turn_pending)
        due, reason = seat.trigger()
        # R-0419: warm cache wait is cache-warm, never usage-limit-turn-wait.
        self.assertFalse(due)
        self.assertEqual(reason, "cache-warm")

    def test_after_the_reset_the_pass_is_due_again_and_the_mark_clears(self):
        seat = Seat()
        seat.usage_limit_until = warm.now() - 1
        seat.usage_limit_turn_pending = True
        due, reason = seat.trigger()
        self.assertTrue(due, reason)
        self.assertFalse(seat.usage_limit_turn_pending)

    def test_explicit_offline_request_is_not_a_native_retry_hold(self):
        seat = Seat()
        seat.usage_limit_until = warm.now() + 3600
        seat.usage_limit_turn_pending = True
        due, reason = seat.trigger(manual=True)
        self.assertTrue(due, reason)
        self.assertTrue(seat.usage_limit_turn_pending)

    def test_usage_wait_retains_the_earlier_main_idle_deadline(self):
        seat = Seat()
        seat.idle_anchor = warm.now()
        seat.usage_limit_until = warm.now() + 3600
        seat.timer_deadline = None
        seat.timer_generation = 7
        seat.rearm_usage_wait()
        self.assertEqual(seat.timer_deadline, seat.idle_anchor + warm.CACHE_WINDOW_COMPACT_SECONDS)
        self.assertLess(seat.timer_deadline, seat.usage_limit_until)
        self.assertEqual(seat.timer_kind, "compact")
        self.assertFalse(seat.offline_retry_timer)
        first = (seat.timer_deadline, seat.timer_generation)
        seat.rearm_usage_wait()
        self.assertEqual((seat.timer_deadline, seat.timer_generation), first)
        self.assertEqual(len(seat.logged), 1)

    def test_expired_reset_recheck_is_immediate_but_not_in_the_past(self):
        seat = Seat()
        seat.usage_limit_until = warm.now() - 10
        seat.timer_deadline = None
        seat.timer_generation = 0
        before = warm.now()
        seat.rearm_usage_wait()
        self.assertGreater(seat.timer_deadline, before)
        self.assertLess(seat.timer_deadline, before + 3)

    def test_quota_pending_cannot_hold_a_main_session_idle_over_fifty_five_minutes(self):
        seat = Seat()
        seat.usage_limit_until = warm.now() + 3600
        seat.usage_limit_turn_pending = True
        self.assertTrue(seat.trigger()[0])

    def test_capacity_and_quota_never_shortcut_a_warm_main_session(self):
        # R-0299, R-0419 and R-0449: 90% of the reported window (above the 85%
        # trigger) starts the pass at the safe end of the turn, not after 55
        # quiet minutes, and a usage limit never holds it back. The old
        # expectation here demanded the full cache window for the size rule;
        # that is the bug being repaired.
        seat = Seat()
        seat.idle_anchor = warm.now() - 10
        seat.current_tokens = 900000
        seat.current_context_window_tokens = 1000000
        seat.usage_limit_until = warm.now() + 3600
        seat.usage_limit_turn_pending = True
        self.assertEqual(seat.trigger(), (True, "size-trigger"))

    def test_a_compact_limit_keeps_its_old_meaning(self):
        seat = Seat()
        seat.hold(LIMIT_RECORD["message"]["content"][0]["text"])
        self.assertFalse(seat.usage_limit_turn_pending)
        self.assertNotEqual(seat.trigger()[1], "usage-limit-turn-wait")


class QuotaResetIntegration(unittest.TestCase):
    """Drive the real attempt dispatch, with only the downstream fold stubbed."""

    def test_consumed_timer_rearms_hold_then_rechecks_after_reset(self):
        from unittest.mock import patch

        class RuntimeSeat(Seat):
            attempt = warm.Supervisor.attempt
            _rearm_usage_limit_wait = warm.Supervisor._rearm_usage_limit_wait
            _offline_compact_trigger = warm.Supervisor._offline_compact_trigger

            def _refresh_cache_policy_for_action(self):
                return True

            def _write_state(self):
                pass

            def _offline_compact_attempt(self, manual=False):
                due, reason = self._offline_compact_trigger(manual=manual)
                return ("not-needed", None) if due else ("not-due", reason)

        seat = RuntimeSeat()
        seat.idle_anchor = 950.0
        seat.usage_limit_until = 2000.0
        seat.usage_limit_turn_pending = True
        seat.timer_generation = 7
        seat.timer_deadline = None  # the event loop consumed its due timer
        seat.timer_kind = None
        seat.offline_retry_timer = False
        seat.offline_stall_due_at = 999.0
        seat.session_id = "synthetic-quota-reset"
        # R-0419: the usage hold no longer re-times the offline trigger; the
        # ordinary main-idle deadline (950 + 3300) is retained.
        with patch.object(warm, "now", return_value=1000.0), \
                patch.object(warm, "_compaction_settings_module", return_value=None):
            self.assertFalse(seat.attempt(7))
        self.assertEqual((seat.timer_deadline, seat.timer_kind, seat.timer_generation),
                         (4250.0, "compact", 8))
        self.assertTrue(seat.usage_limit_turn_pending)
        generation = seat.timer_generation
        seat.timer_deadline = None
        seat.timer_kind = None
        with patch.object(warm, "now", return_value=4250.0), \
                patch.object(warm, "_compaction_settings_module", return_value=None):
            self.assertFalse(seat.attempt(generation))
        self.assertFalse(seat.usage_limit_turn_pending)
        self.assertEqual(seat.last_state_transition, "offline-compact:not-needed")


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


RESUME_SCREEN = """\u273b Cooked for 6s \u00b7 done 5:35 AM
  Resume this conversation?
  This conversation has been inactive for 1h 52m and is 903.8k tokens long. Resuming it
  will use about 12% of your 5-hour usage limit.
  \u276f 1. Resume
    2. Start a new conversation  Claude can look this one up if you refer to it later
  Enter to confirm \u00b7 Esc to resume
"""


class ResumeDialog(unittest.TestCase):
    def test_the_captured_resume_dialog_is_answered_with_enter(self):
        dialog = warm.match_known_dialog(RESUME_SCREEN)
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.dialog_id, "resume-conversation")
        self.assertEqual(dialog.dismiss_key, b"\r")
        self.assertEqual(warm.ClaudeScreenClassifier()._classify(RESUME_SCREEN), "blocked")
        self.assertTrue(dialog.allow_blocked)

    def test_a_new_conversation_highlight_or_a_rewording_is_never_keyed(self):
        moved = RESUME_SCREEN.replace("\u276f 1. Resume", "  1. Resume").replace(
            "    2. Start a new", "  \u276f 2. Start a new")
        self.assertIsNone(warm.match_known_dialog(moved))
        reworded = RESUME_SCREEN.replace("Resume this conversation?", "Continue this session?")
        self.assertIsNone(warm.match_known_dialog(reworded))


class ResumeDialogAtStartup(unittest.TestCase):
    def test_a_starting_seat_may_answer_the_startup_dialogs_and_nothing_else(self):
        seat = types.SimpleNamespace(status="starting", mailcortex_input_dirty=False)
        self.assertFalse(warm._dialog_owner_busy(seat, "resume-conversation"))
        self.assertFalse(warm._dialog_owner_busy(seat, "usage-limit-stop-and-wait"))
        self.assertTrue(warm._dialog_owner_busy(seat, "autocompact-400k"))
        self.assertTrue(warm._dialog_owner_busy(seat))

    def test_a_typed_draft_still_blocks_the_resume_answer(self):
        seat = types.SimpleNamespace(status="starting", mailcortex_input_dirty=True)
        self.assertTrue(warm._dialog_owner_busy(seat, "resume-conversation"))


class StartingStall(unittest.TestCase):
    def seat(self):
        seat = types.SimpleNamespace(status="starting", logged=[], notices=[],
                                     mailcortex_admission_lock=object(),
                                     _mailcortex_poll_screen=lambda timeout: False)
        seat._guard_log = lambda event, **fields: seat.logged.append(event)
        seat._notice = seat.notices.append
        return seat

    def test_a_seat_stuck_at_starting_pages_once(self):
        seat = self.seat()
        clock = [1000.0]
        saved = warm.monotonic
        warm.monotonic = lambda: clock[0]
        try:
            warm.Supervisor._check_starting_stall(seat)          # first sight
            clock[0] += warm.STARTING_STALL_SECONDS - 1
            warm.Supervisor._check_starting_stall(seat)
            self.assertEqual(seat.logged, [])
            clock[0] += 2
            warm.Supervisor._check_starting_stall(seat)
            warm.Supervisor._check_starting_stall(seat)
            self.assertEqual(seat.logged, ["seat-stuck-starting"])
            self.assertIn("seat-stuck-starting", warm.OPERATOR_ALERT_EVENTS)
        finally:
            warm.monotonic = saved

    def test_a_plain_seat_waiting_for_its_first_turn_never_pages(self):
        seat = self.seat()
        del seat._mailcortex_poll_screen      # plain claude-warm keeps the PTY lock
        saved = warm.monotonic
        clock = [1000.0]
        warm.monotonic = lambda: clock[0]
        try:
            warm.Supervisor._check_starting_stall(seat)
            clock[0] += warm.STARTING_STALL_SECONDS * 3
            warm.Supervisor._check_starting_stall(seat)
            self.assertEqual(seat.logged, [])
        finally:
            warm.monotonic = saved

    def test_leaving_starting_resets_the_watch(self):
        seat = self.seat()
        seat.starting_seen_at, seat.starting_stall_alerted = 1.0, True
        seat.status = "idle"
        warm.Supervisor._check_starting_stall(seat)
        self.assertIsNone(seat.starting_seen_at)
        self.assertFalse(seat.starting_stall_alerted)


if __name__ == "__main__":
    unittest.main()
