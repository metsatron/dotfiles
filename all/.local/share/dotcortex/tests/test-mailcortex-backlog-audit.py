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


if __name__ == "__main__":
    unittest.main()
