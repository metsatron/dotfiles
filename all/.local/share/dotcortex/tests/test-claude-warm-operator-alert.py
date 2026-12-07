#!/usr/bin/env python3
"""Tests for the claude-warm operator alarm. No network: urlopen is replaced."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
WARM = ROOT / "all/.local/bin/claude-warm"


def load_warm():
    loader = importlib.machinery.SourceFileLoader("claude_warm_alert_test", str(WARM))
    spec = importlib.util.spec_from_loader("claude_warm_alert_test", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["claude_warm_alert_test"] = module
    loader.exec_module(module)
    return module


warm = load_warm()


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return b'{"ok": true}'


class OperatorAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.ledger = base / "alerts.jsonl"
        self.channel_dir = base / "telegram-seat"
        self.channel_dir.mkdir()
        (self.channel_dir / ".env").write_text("TELEGRAM_BOT_TOKEN=123:abc\n")
        (self.channel_dir / "access.json").write_text(json.dumps({"allowFrom": ["42"]}))
        self.saved_env = dict(os.environ)
        # Round 6 (test-alarm leak): never inherit a real Telegram state dir or
        # agent label from the environment -- clear the alarm env first, then
        # install this suite's own FAKE route (token 123:abc, urlopen faked).
        for var in ("TELEGRAM_STATE_DIR", "CLAUDE_IDLE_ALERT_STATE_DIR",
                    "CLAUDE_WARM_HERDR_AGENT", "CLAUDE_WARM_TEST"):
            os.environ.pop(var, None)
        os.environ["CLAUDE_IDLE_ALERT_LEDGER"] = str(self.ledger)
        os.environ["TELEGRAM_STATE_DIR"] = str(self.channel_dir)
        os.environ["CLAUDE_WARM_HERDR_AGENT"] = "Fable"
        self.requests = []
        self.sent = threading.Event()
        import urllib.request
        self.real_urlopen = urllib.request.urlopen

        def fake_urlopen(request, timeout=None):
            self.requests.append((request.full_url, request.data.decode(), timeout))
            self.sent.set()
            return FakeResponse()

        urllib.request.urlopen = fake_urlopen
        obj = warm.Supervisor.__new__(warm.Supervisor)
        obj.channel = "claude-test-channel-0001"
        # Deliberately NOT one of operator_alert.TEST_FIXTURE_SESSIONS: this
        # suite exercises the real paging path (with urlopen faked), so its
        # session id must stay pageable.
        obj.session_id = "11111111-2222-4333-8444-555555555555"
        obj.watched_servers = set()
        obj.development_channel_opt_ins = set()
        obj.guard_log_path = base / "guard.log"
        obj.channel_health = "field"
        obj._debug = lambda message: None
        self.obj = obj

    def tearDown(self):
        import urllib.request
        urllib.request.urlopen = self.real_urlopen
        # Round 6: nothing may have gone outward -- every request this suite
        # made went through the faked urlopen to the fixture token, never to a
        # real bot endpoint.
        for url, _body, _timeout in self.requests:
            self.assertIn("/bot123:abc/sendMessage", url)
        os.environ.clear()
        os.environ.update(self.saved_env)
        self.tmp.cleanup()

    def ledger_rows(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def wait_delivered(self):
        self.assertTrue(self.sent.wait(5), "no Telegram request was made")
        for _ in range(50):
            if any(row.get("delivery") == "delivered" for row in self.ledger_rows()):
                return
            threading.Event().wait(0.05)
        self.fail("delivery outcome never ledgered")

    def success_fixture(self):
        source = Path(self.tmp.name) / "private-derived.jsonl"
        source.write_text('{}\n')
        self.obj.transcript_path = source
        self.obj.pid = 123
        self.obj._pty_still_owned = lambda: True
        self.obj.offline_success_pending = {
            "session": self.obj.session_id, "source": str(source.resolve()), "pid": 123,
        }
        return {"kind": "event", "channel": self.obj.channel, "event": "session-start",
                "session_id": self.obj.session_id, "transcript_path": str(source)}

    def test_verified_session_start_sends_one_success_without_private_details(self):
        message = self.success_fixture()
        # Exercise the accepted SessionStart branch, not just a sender helper.
        self.obj._note_lifecycle_event = lambda: None
        self.obj._set_transcript = lambda path: None
        self.obj.hold_timer = self.obj.dialog_timer = None
        self.obj.screen_classifier = warm.ClaudeScreenClassifier()
        self.obj.startup_idle_restored = False
        self.obj._register_herdr = lambda: None
        self.obj._write_state = lambda: None
        self.assertEqual(self.obj._handle_event(message), {"ok": True})
        self.wait_delivered()
        self.obj._handle_event(message)
        self.assertEqual(len(self.requests), 1)
        text = urllib.parse.parse_qs(self.requests[0][1])["text"][0]
        self.assertIn("Fable", text)
        self.assertIn("offline compaction complete", text)
        self.assertNotIn(str(self.obj.transcript_path), text)
        self.assertNotIn(self.obj.session_id, text)
        self.assertIsNone(self.obj.offline_success_pending)

    def test_success_requires_matching_derived_adoption_not_spawn_or_failed_launch(self):
        message = self.success_fixture()
        self.assertEqual(self.requests, [])  # pending spawn alone is silent
        for change in ({"event": "stop"}, {"session_id": "wrong"},
                       {"transcript_path": "/nonexistent/private-history"}):
            self.obj._confirm_offline_success(dict(message, **change))
        self.obj.pid = 124
        self.obj._confirm_offline_success(message)
        self.obj.pid = 123
        self.obj._pty_still_owned = lambda: False
        self.obj._confirm_offline_success(message)
        self.obj._pty_still_owned = lambda: True
        self.obj.offline_success_pending = None  # failed/abandoned relaunch
        self.obj._confirm_offline_success(message)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.ledger.exists())

    def test_distinct_successes_in_same_epoch_each_notify_and_fields_stay_private(self):
        for session in ("11111111-2222-4333-8444-555555555555",
                        "22222222-3333-4444-8555-666666666666"):
            self.obj.session_id = session
            self.sent.clear()
            self.obj._guard_log("offline-compact:verified-success",
                                private_path="/private/transcript", body="PRIVATE BODY")
            self.wait_delivered()
            self.obj._guard_log("offline-compact:verified-success")
        self.assertEqual(len(self.requests), 2)
        for _, body, _ in self.requests:
            text = urllib.parse.parse_qs(body)["text"][0]
            self.assertNotIn("/private/transcript", text)
            self.assertNotIn("PRIVATE BODY", text)

    def test_each_failure_event_alarms_with_seat_reason_and_numbers(self):
        for event in sorted(warm.OPERATOR_ALERT_EVENTS):
            with self.subTest(event=event):
                self.requests.clear()
                self.sent.clear()
                self.obj.operator_alert_sent = {}
                self.obj._guard_log(event, reason="ceiling-not-met", total_reload_tokens=161745,
                                    ceiling_tokens=70000)
                self.wait_delivered()
                url, body, timeout = self.requests[0]
                self.assertIn("/bot123:abc/sendMessage", url)
                self.assertIn("chat_id=42", body)
                self.assertIn("Fable", body)
                self.assertIn("ceiling-not-met", body)
                self.assertIn("161745", body)
                self.assertEqual(timeout, 10)

    def test_alarms_are_formatted_and_never_claim_what_did_not_happen(self):
        self.obj._guard_log("offline-compact:over-ceiling", reason="tail-exceeds-ceiling",
                            total_reload_tokens=96452, ceiling_tokens=70000)
        self.wait_delivered()
        body = urllib.parse.parse_qs(self.requests[0][1])
        self.assertEqual(body["parse_mode"], ["MarkdownV2"])
        text = body["text"][0]
        self.assertIn("compacting, but still over target", text)
        self.assertIn("Predicted reload 96k, target 70k\\.", text)
        self.assertNotIn("Nothing was compacted", text)

    def test_every_alarm_event_has_its_own_wording(self):
        spec = importlib.util.spec_from_file_location(
            "alert_wording", ROOT / "all/.local/lib/dotcortex/operator_alert.py")
        alert = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(alert)
        self.assertEqual(set(warm.OPERATOR_ALERT_EVENTS) - set(alert.MESSAGES), set())

    def test_a_formatting_refusal_still_delivers_the_alarm_unformatted(self):
        import urllib.request
        accepting = urllib.request.urlopen

        def refuse_markdown(request, timeout=None):
            if b"parse_mode" in request.data:
                self.requests.append((request.full_url, request.data.decode(), timeout))
                raise urllib.error.HTTPError(request.full_url, 400, "bad markdown", None, None)
            return accepting(request, timeout)

        urllib.request.urlopen = refuse_markdown
        self.obj._guard_log("offline-compact:failed", reason="chain-mismatch")
        self.wait_delivered()
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("parse_mode", self.requests[1][1])

    def test_the_fable_night_events_are_all_alarms(self):
        for event in ("offline-compact:failed",
                      "compaction-failed", "decider-compact-backoff", "channel-attach-failed"):
            self.assertIn(event, warm.OPERATOR_ALERT_EVENTS)
        # The native fallback refuses quietly; it is not an operator alarm.
        self.assertNotIn("offline-compact:native-fallback", warm.OPERATOR_ALERT_EVENTS)

    def test_an_identical_repeat_is_ledgered_but_not_resent(self):
        self.obj._guard_log("compaction-failed", reason="transcript-rejected")
        self.wait_delivered()
        self.sent.clear()
        self.obj._guard_log("compaction-failed", reason="transcript-rejected")
        self.assertFalse(self.sent.wait(0.5))
        self.assertEqual(len(self.requests), 1)
        self.assertIn("suppressed-repeat", [row.get("delivery") for row in self.ledger_rows()])

    def test_a_different_reason_is_sent(self):
        self.obj._guard_log("compaction-failed", reason="transcript-rejected")
        self.wait_delivered()
        self.sent.clear()
        self.obj._guard_log("compaction-failed", reason="timeout")
        self.assertTrue(self.sent.wait(5))
        self.assertEqual(len(self.requests), 2)

    def test_a_repeating_failure_alarms_once_per_stop(self):
        """Round 5 (D4a nit): operator alarms are deduped by reason WITHIN one
        Stop -- a failure that repeats on every attempt sends one alarm per Stop,
        and the next Stop can alarm again."""
        self.obj.completed_turn_epoch = 7
        self.obj.operator_alert_sent = {}
        self.obj._guard_log("offline-compact:failed", reason="ceiling-not-met")
        self.wait_delivered()
        self.sent.clear()
        for _ in range(3):  # the same failure repeats within this Stop
            self.obj._guard_log("offline-compact:failed", reason="ceiling-not-met")
        self.assertFalse(self.sent.wait(0.5))
        self.assertEqual(len(self.requests), 1)
        self.assertIn("suppressed-repeat", [row.get("delivery") for row in self.ledger_rows()])
        # a different reason in the same Stop still alarms
        self.obj._guard_log("offline-compact:failed", reason="chain-mismatch")
        self.assertTrue(self.sent.wait(5))
        self.assertEqual(len(self.requests), 2)
        # the next Stop re-arms the alarm for the repeated reason
        self.sent.clear()
        self.obj.completed_turn_epoch = 8
        self.obj._guard_log("offline-compact:failed", reason="ceiling-not-met")
        self.assertTrue(self.sent.wait(5))
        self.assertEqual(len(self.requests), 3)

    def test_no_recipient_is_guessed(self):
        (self.channel_dir / "access.json").write_text(json.dumps({"allowFrom": ["42", "43"]}))
        self.obj._guard_log("compaction-failed", reason="timeout")
        self.assertFalse(self.sent.wait(0.5))
        self.assertEqual(self.ledger_rows()[0]["event"], "compaction-failed")

    def test_fallback_route_is_used_when_the_seat_has_no_bot(self):
        empty = Path(self.tmp.name) / "telegram-sibling-none"
        empty.mkdir()
        os.environ["TELEGRAM_STATE_DIR"] = str(empty)
        os.environ["CLAUDE_IDLE_ALERT_STATE_DIR"] = str(self.channel_dir)
        self.obj._guard_log("offline-compact:failed", reason="ceiling-not-met")
        self.wait_delivered()

    def test_an_ordinary_event_raises_no_alarm(self):
        self.obj._guard_log("offline-compact:not-due", reason="cache-warm")
        self.assertFalse(self.sent.wait(0.3))
        self.assertFalse(self.ledger.exists())

    def test_a_network_failure_never_raises_and_is_ledgered(self):
        import urllib.request

        def broken(request, timeout=None):
            self.sent.set()
            raise OSError("down")

        urllib.request.urlopen = broken
        self.obj._guard_log("compaction-failed", reason="timeout")
        self.assertTrue(self.sent.wait(5))
        for _ in range(50):
            outcomes = [row.get("delivery") for row in self.ledger_rows()]
            if "failed:OSError" in outcomes:
                return
            threading.Event().wait(0.05)
        self.fail(f"failure not ledgered: {outcomes}")

    def test_claude_warm_test_env_refuses_to_page(self):
        """Round 6 (test-alarm leak): with CLAUDE_WARM_TEST=1 the alarm is
        ledgered locally only -- no route is resolved, no request is made, so
        a test run can never page the operator's real Telegram."""
        os.environ["CLAUDE_WARM_TEST"] = "1"
        try:
            self.obj.operator_alert_sent = {}
            self.obj._guard_log("compaction-failed", reason="timeout")
            self.assertFalse(self.sent.wait(0.5), "a request was made despite CLAUDE_WARM_TEST=1")
            self.assertEqual(self.requests, [])
            deliveries = [row.get("delivery") for row in self.ledger_rows()]
            self.assertIn("test-suppressed", deliveries)
            self.assertNotIn("no-route", deliveries)
        finally:
            os.environ.pop("CLAUDE_WARM_TEST", None)

    def test_a_known_fixture_session_id_refuses_to_page(self):
        """Round 6 (test-alarm leak): a known test-fixture session id refuses
        to page even without CLAUDE_WARM_TEST -- the suites that run
        claude-warm use exactly these ids."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "dotcortex_operator_alert_probe",
            ROOT / "all/.local/lib/dotcortex/operator_alert.py",
        )
        alert_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(alert_mod)
        self.assertIn("fixture-session", alert_mod.TEST_FIXTURE_SESSIONS)
        for fixture_id in sorted(alert_mod.TEST_FIXTURE_SESSIONS):
            with self.subTest(fixture_id=fixture_id):
                self.requests.clear()
                self.sent.clear()
                self.obj.session_id = fixture_id
                self.obj.operator_alert_sent = {}
                self.obj._guard_log("compaction-failed", reason="timeout")
                self.assertFalse(self.sent.wait(0.5))
                self.assertEqual(self.requests, [])
                self.assertIn("test-suppressed",
                              [row.get("delivery") for row in self.ledger_rows()])
        # a production-shaped session id is NOT refused
        self.obj.session_id = "11111111-2222-4333-8444-555555555555"
        self.obj.operator_alert_sent = {}
        self.obj._guard_log("compaction-failed", reason="timeout")
        self.wait_delivered()


if __name__ == "__main__":
    unittest.main()
