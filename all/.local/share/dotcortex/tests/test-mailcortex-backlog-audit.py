#!/usr/bin/env python3
"""The watcher's backlog audit gate: one wake for a backlog, then normal flow."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
WATCHER = ROOT / "all/.local/bin/mailcortex-seat-watcher"


def load_watcher():
    loader = importlib.machinery.SourceFileLoader("mailcortex_watcher_audit", str(WATCHER))
    spec = importlib.util.spec_from_loader("mailcortex_watcher_audit", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mailcortex_watcher_audit"] = module
    loader.exec_module(module)
    return module


w = load_watcher()


class BacklogAudit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.mailbox = base / "consorts" / "ecco"
        for leaf in ("new", "cur", "tmp"):
            (self.mailbox / leaf).mkdir(parents=True)
        self.receipts = {}
        self.sent = []
        self.saved = (w.MAILCORTEX.runtime_root, w.MAILCORTEX.deliver, w.safe_receipt,
                      w.BACKLOG_AUDIT_COUNT)
        w.MAILCORTEX.runtime_root = lambda: base / "runtime"
        w.safe_receipt = lambda seat, mid: self.receipts.get(mid)
        w.MAILCORTEX.deliver = self.fake_deliver
        w.BACKLOG_AUDIT_COUNT = 3
        self.record = {"mailbox": "consorts/ecco"}
        self.counter = 0

    def tearDown(self):
        (w.MAILCORTEX.runtime_root, w.MAILCORTEX.deliver, w.safe_receipt,
         w.BACKLOG_AUDIT_COUNT) = self.saved
        self.tmp.cleanup()

    def mail(self, mid):
        self.counter += 1
        path = self.mailbox / "new" / f"{self.counter:04d}.mail"
        path.write_text(f"Message-ID: <{mid}@kikin.helm>\nSubject: s\n\nbody\n")
        return f"<{mid}@kikin.helm>"

    def fake_deliver(self, args):
        self.sent.append(args)
        self.mail("audit-request")
        return 0

    def test_a_small_fresh_mailbox_is_not_gated(self):
        self.mail("a")
        self.mail("b")
        self.assertEqual(w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9), (None, set()))
        self.assertEqual(self.sent, [])

    def test_a_backlog_gets_one_audit_wake_and_nothing_else(self):
        for name in ("a", "b", "c"):
            self.mail(name)
        audit_mid, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        self.assertEqual(audit_mid, "<audit-request@kikin.helm>")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0].to, "ecco@kikin.helm")
        # A second scan keeps the same single wake and sends no second request.
        self.assertEqual(w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 5)[0], audit_mid)
        self.assertEqual(len(self.sent), 1)

    def test_closing_the_request_lifts_the_pause_and_skips_only_the_audited_mail(self):
        old = [self.mail(n) for n in ("a", "b", "c")]
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        self.receipts[old[0]] = {"handling_state": "handling_expired"}
        self.receipts[audit_mid] = {"handling_state": "handling_completed"}
        newer = self.mail("arrived-later")
        audit_mid2, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 60)
        self.assertIsNone(audit_mid2)
        self.assertEqual(audited, {old[1], old[2]})
        self.assertNotIn(newer, audited)

    def test_a_stalled_audit_times_out_and_normal_flow_resumes(self):
        for name in ("a", "b", "c"):
            self.mail(name)
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        later = 1e9 + w.BACKLOG_AUDIT_MAX_SECONDS + 1
        audit_mid, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=later)
        self.assertIsNone(audit_mid)
        self.assertEqual(w.backlog_audit_load("ecco")["outcome"], "timed_out")

    def test_the_state_clears_once_every_audited_mail_is_handled(self):
        old = [self.mail(n) for n in ("a", "b", "c")]
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        for mid in old + [audit_mid]:
            self.receipts[mid] = {"handling_state": "handling_completed"}
        self.assertEqual(w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 9), (None, set()))
        self.assertIsNone(w.backlog_audit_load("ecco"))

    def test_wake_lost_on_the_audit_mail_closes_the_gate(self):
        old = [self.mail(n) for n in ("a", "b", "c")]
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        snapshot = w.backlog_audit_load("ecco")["snapshot"]  # mailbox order, not creation order
        self.assertCountEqual(snapshot, old)
        self.receipts[audit_mid] = {"wake_state": "wake_lost", "handling_state": None}
        newer = self.mail("arrived-later")
        audit_mid2, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 60)
        state = w.backlog_audit_load("ecco")
        self.assertIsNone(audit_mid2)
        self.assertEqual(state["outcome"], "wake_lost")
        self.assertTrue(state["done"])
        self.assertEqual(state["snapshot"], snapshot)
        self.assertEqual(audited, set(old))
        self.assertNotIn(newer, audited)
        self.assertNotEqual(self.receipts[audit_mid].get("handling_state"), "handling_completed")

    def test_an_open_wake_on_the_audit_mail_keeps_the_gate_active(self):
        for name in ("a", "b", "c"):
            self.mail(name)
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        self.receipts[audit_mid] = {"wake_state": "injected", "handling_state": None}
        again, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 60)
        self.assertEqual(again, audit_mid)
        self.assertFalse(w.backlog_audit_load("ecco")["done"])

    def test_a_timed_out_audit_is_retried_once_the_retry_window_passes(self):
        # Ecco, 2026-12-06: a timed-out audit froze 637 mails forever, because the
        # audited snapshot stayed suppressed and nothing ever re-offered it.
        old = [self.mail(n) for n in ("a", "b", "c")]
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        done_at = 1e9 + w.BACKLOG_AUDIT_MAX_SECONDS + 1
        self.assertEqual(w.backlog_audit_gate("ecco", self.record, self.mailbox, now=done_at), (None, set(old)))
        retry = done_at + w.BACKLOG_AUDIT_RETRY_SECONDS + 1
        audit_mid, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=retry)
        self.assertEqual(len(self.sent), 2)  # one fresh audit request: still one wake, not one per mail
        self.assertEqual(audited, set())
        state = w.backlog_audit_load("ecco")
        self.assertFalse(state["done"])
        self.assertEqual(state["audit_mid"], audit_mid)
        self.assertEqual(state["attempt"], 2)

    def test_a_lost_audit_wake_is_retried_but_not_before_the_window(self):
        for name in ("a", "b", "c"):
            self.mail(name)
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        self.receipts[audit_mid] = {"wake_state": "wake_lost"}
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 30)
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 60)
        self.assertEqual(len(self.sent), 1)  # no tight loop of audit requests
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 30 + w.BACKLOG_AUDIT_RETRY_SECONDS + 1)
        self.assertEqual(len(self.sent), 2)

    def fail_attempts(self, start):
        """Run audits to failure (timed out) until attempts are spent; return the time after."""
        t = start
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=t)
        for _ in range(w.BACKLOG_AUDIT_MAX_ATTEMPTS):
            t += w.BACKLOG_AUDIT_MAX_SECONDS + 1
            w.backlog_audit_gate("ecco", self.record, self.mailbox, now=t)   # times out
            t += w.BACKLOG_AUDIT_RETRY_SECONDS + 1
            w.backlog_audit_gate("ecco", self.record, self.mailbox, now=t)   # retry or exhaust
        return t

    def test_retries_stop_after_the_attempt_cap_and_alarm_once(self):
        # Metsatron, Telegram 15085 (R-0113): stop after 3 tries and alert.
        old = [self.mail(n) for n in ("a", "b", "c")]
        alarms = []
        saved = w.herald_notify
        w.herald_notify = lambda event: alarms.append(event) or True
        try:
            t = self.fail_attempts(1e9)
            self.assertEqual(len(self.sent), w.BACKLOG_AUDIT_MAX_ATTEMPTS)
            self.assertEqual(len(alarms), 1)
            self.assertEqual(alarms[0]["kind"], "mail_backlog_audit_exhausted")
            later = t + 10 * (w.BACKLOG_AUDIT_MAX_SECONDS + w.BACKLOG_AUDIT_RETRY_SECONDS)
            audit_mid, audited = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=later)
            self.assertIsNone(audit_mid)
            # the held set is the last snapshot: the original mail plus earlier unanswered audit requests
            self.assertTrue(set(old) <= audited)
            self.assertEqual(len(self.sent), w.BACKLOG_AUDIT_MAX_ATTEMPTS)  # no fourth audit
            self.assertEqual(len(alarms), 1)                                # no second alarm
            # the alarm tells its reader how to end the hold (Bunta, review of 5ce06dec6)
            self.assertIn("backlog-audit/ecco.json", alarms[0]["summary"])
            # the documented reset: move the state file aside, and the next scan sends one fresh audit
            w.backlog_audit_path("ecco").rename(w.backlog_audit_path("ecco").with_suffix(".json.reset"))
            audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=later + 1)
            self.assertIsNotNone(audit_mid)
            self.assertEqual(len(self.sent), w.BACKLOG_AUDIT_MAX_ATTEMPTS + 1)
        finally:
            w.herald_notify = saved

    def test_the_reset_clause_survives_the_summary_cap_for_a_long_seat_name(self):
        seat = "s" * 60
        state = {"attempt": 3, "outcome": "wake_lost", "snapshot": ["m"] * 9999, "audit_mid": "x"}
        events = []
        saved = w.herald_notify
        w.herald_notify = lambda event: events.append(event) or True
        try:
            w.backlog_audit_alarm(seat, self.record, state, now=1e9)
        finally:
            w.herald_notify = saved
        self.assertLessEqual(len(events[0]["summary"]), 180)
        self.assertIn(f"backlog-audit/{seat}.json", events[0]["summary"])

    def test_an_undelivered_exhaustion_alarm_is_retried(self):
        for name in ("a", "b", "c"):
            self.mail(name)
        calls = []
        saved = w.herald_notify
        w.herald_notify = lambda event: calls.append(event) and False
        try:
            t = self.fail_attempts(1e9)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("alarm_at", w.backlog_audit_load("ecco"))
            w.herald_notify = lambda event: calls.append(event) or True
            w.backlog_audit_gate("ecco", self.record, self.mailbox, now=t + 60)
            self.assertEqual(len(calls), 2)
            self.assertIn("alarm_at", w.backlog_audit_load("ecco"))
        finally:
            w.herald_notify = saved

    def test_a_closed_audit_is_never_retried(self):
        old = [self.mail(n) for n in ("a", "b", "c")]
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        self.receipts[audit_mid] = {"handling_state": "handling_completed"}
        far = 1e9 + 10 * (w.BACKLOG_AUDIT_MAX_SECONDS + w.BACKLOG_AUDIT_RETRY_SECONDS)
        self.assertEqual(w.backlog_audit_gate("ecco", self.record, self.mailbox, now=far), (None, set(old)))
        self.assertEqual(len(self.sent), 1)

    def test_wake_lost_outcome_is_not_recorded_as_handling_completed(self):
        for name in ("a", "b", "c"):
            self.mail(name)
        audit_mid, _ = w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9)
        self.receipts[audit_mid] = {"wake_state": "wake_lost"}
        w.backlog_audit_gate("ecco", self.record, self.mailbox, now=1e9 + 30)
        state = w.backlog_audit_load("ecco")
        self.assertEqual(state["outcome"], "wake_lost")
        self.assertEqual(self.receipts[audit_mid].get("handling_state"), None)


if __name__ == "__main__":
    unittest.main()
