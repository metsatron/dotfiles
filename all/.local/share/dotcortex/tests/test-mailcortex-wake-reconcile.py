#!/usr/bin/env python3
#!/usr/bin/env python3
"""A1-A8 of ROOTS/MailCortex/wake-lane-defer-orphan/SPEC.md, revision 3.

The 30 Nov defect: requeue_with_attempts wrote `reason="<base>_deferred"` while
requeue_stalled compared bare reasons, so a deferred wake was invisible to the seat
(the mail was in cur/, the scan reads new/) and skipped by the recovery function. 383
fleet receipts, 48 of them in a day; one was an urgent relaunch that had to be done by
hand. Every test here fails on that code and passes on the fix.

Revision 2 adds Ecco's conditions: A6 the move and its receipt are atomic, A7 the
one-shot reconcile and the watcher cannot both carry the same message, A5 is a
consumer inventory (no suffix comparison anywhere) rather than a round-trip, and A3
asserts the exact report field plus both controls.

Revision 3 adds A8 and amends A3: a completion with no injected wake is evidence when
the mail was READ before it was completed, and the read is proven by a timestamp -
`read_at` on the receipt, or the seen transition's ctime where the field is absent.
A Maildir seen flag on its own is current state and cannot order a completion, which
is why A8 asserts both directions: completion-before-read recoverable, read-before-
completion terminal.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import inspect
import json
import os
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[5]
WATCHER = ROOT / "all/.local/bin/mailcortex-seat-watcher"
MAILCORTEX_BIN = ROOT / "all/.local/bin/mailcortex"
RECONCILER = ROOT / "all/.local/bin/mailcortex-wake-reconcile"
SEAT = "builder"
NOW = 1_000_000.0


def load_module(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    loader.exec_module(module)
    return module


def mail_file(mid: str) -> str:
    return ("From: hermes@kikin.helm\nTo: builder@kikin.helm\n"
            f"Subject: fixture\nMessage-ID: {mid}\nDate: Mon, 30 Nov 2026 03:00:00 +1100\n\nbody\n")


class WakeFixture(unittest.TestCase):
    module_name = "seat_watcher_wake_reconcile"

    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in
                       ("HOME", "MAILCORTEX_ROOT", "MAILCORTEX_RUNTIME")}
        self.home = Path(tempfile.mkdtemp(prefix="wake-reconcile-"))
        os.environ["HOME"] = str(self.home)
        os.environ["MAILCORTEX_ROOT"] = str(self.home / "Mail")
        os.environ["MAILCORTEX_RUNTIME"] = str(self.home / "state")
        self.watcher = load_module(WATCHER, self.module_name)
        self.mailcortex = self.watcher.MAILCORTEX
        self.mailbox = self.home / "Mail" / "consorts" / SEAT
        for sub in ("new", "cur", "tmp"):
            (self.mailbox / sub).mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- fixture helpers -------------------------------------------------
    def deliver(self, mid: str, folder: str = "cur", seen: bool = True) -> Path:
        flags = ":2,S" if seen else ":2,"
        path = self.mailbox / folder / f"1_{mid.strip('<>').split('@')[0]}.kikin-kushi{flags}"
        path.write_text(mail_file(mid), encoding="utf-8")
        return path

    def receipt(self, mid: str, **fields):
        self.mailcortex.write_wake_receipt(SEAT, mid, fields.pop("wake_state", "queued"),
                                           **fields)

    def read(self, mid: str) -> dict:
        return self.mailcortex.load_receipt(SEAT, mid)

    def in_new(self) -> int:
        return len([p for p in (self.mailbox / "new").iterdir() if not p.name.startswith(".")])

    def in_cur(self) -> int:
        return len([p for p in (self.mailbox / "cur").iterdir() if not p.name.startswith(".")])

    # -- named failures on the unfixed tree ------------------------------
    def consumer(self, module, name: str, subject: str):
        """The named consumer, or a failure that says which requirement is missing."""
        function = getattr(module, name, None)
        if function is None:
            self.fail(f"{subject} has no {name}(); SPEC 'Required behaviour' is not "
                      f"implemented on this tree")
        return function

    def reconciler(self):
        """Load the one-shot tool, failing by name when the deliverable is absent."""
        if not RECONCILER.is_file():
            self.fail(f"the one-shot reconcile tool does not exist at {RECONCILER} "
                      f"(SPEC deliverable 3); nothing can re-offer the pre-fix receipts")
        self.reconciler_module = load_module(RECONCILER, f"reconciler_{self.id().rsplit('.', 1)[-1]}")
        return self.reconciler_module


class RecoverableDeferralTest(WakeFixture):
    """A1: the deferred form of a transient reason is re-offered."""

    def test_deferred_reason_is_recoverable(self):
        mid = "<a1@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60, filename=None)
        moved = self.watcher.requeue_stalled(SEAT, self.mailbox, NOW)
        self.assertEqual(moved, 1, "a structured deferred wake must be re-offered exactly once")
        self.assertEqual(self.in_cur(), 0, "the message must leave cur/")
        self.assertEqual(self.in_new(), 1, "the message must be offered again from new/")
        receipt = self.read(mid)
        self.assertEqual(receipt["wake_attempts"], 1, "one attempt must be counted")
        self.assertEqual(receipt["reason"], "busy")
        self.assertFalse(receipt["wake_deferred"],
                         "a re-offered wake is no longer deferred; the stale flag would "
                         "make the next scan skip it")

    def test_legacy_suffixed_reason_is_recoverable(self):
        """The 383 receipts written before the fix carry the suffix, not the flag."""
        mid = "<a1legacy@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy_deferred", wake_attempts=0,
                     wake_updated_at=NOW - 60, filename=None)
        moved = self.watcher.requeue_stalled(SEAT, self.mailbox, NOW)
        self.assertEqual(moved, 1, "a legacy `<base>_deferred` receipt must be re-offered")
        receipt = self.read(mid)
        self.assertEqual(receipt["reason"], "busy", "the suffix is replaced by the base reason")
        self.assertEqual(receipt["wake_attempts"], 1)

    def test_waiting_receipt_is_left_alone(self):
        mid = "<a1wait@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="rate_limited", wake_deferred=True, wake_attempts=0,
                     wake_defer_until=NOW + 900, wake_updated_at=NOW - 60)
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0,
                         "a wake waiting out its cool-off window is not orphaned")
        self.assertEqual(self.read(mid)["wake_attempts"], 0)
        self.assertEqual(self.in_cur(), 1)


class DeferWindowTest(WakeFixture):
    """A2: re-offering respects wake_defer_until."""

    def test_requeue_respects_defer_window(self):
        mid = "<a2@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_defer_until=NOW + 900, wake_updated_at=NOW - 60)
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0,
                         "inside the cool-off window nothing may move")
        self.assertEqual(self.in_cur(), 1)
        self.assertEqual(
            self.watcher.requeue_stalled(SEAT, self.mailbox, NOW + 901), 1,
            "the moment the window closes it must be offered again")
        self.assertEqual(self.in_new(), 1)


class CompletionWithoutInjectionTest(WakeFixture):
    """A3: exact report field, plus both controls."""

    def test_completion_without_injection_is_not_terminal(self):
        mid = "<a3@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     handling_state="handling_completed", wake_updated_at=NOW - 60)
        receipt = self.read(mid)
        predicate = self.consumer(self.watcher, "completion_without_injection", "the watcher")
        self.assertTrue(predicate(receipt),
                        "a completion with wake_attempts=0 and no injected wake is not evidence")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 1,
                         "a premature completion must be re-offered, not treated as terminal")
        reopened = self.read(mid)
        self.assertIsNone(reopened["handling_state"], "a premature completion must clear")
        self.assertEqual(reopened["handling_reopened_from"], "completion_without_injection")
        self.assertEqual(self.in_new(), 1)

    def test_report_names_the_field(self):
        mid = "<a3field@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     handling_state="handling_completed", wake_updated_at=NOW - 60)
        reconciler = self.reconciler()
        rows = reconciler.survey(self.watcher, NOW)
        self.assertEqual(len(rows), 1)
        self.assertIn("completion_without_injection", rows[0],
                      "the report must carry the exact field completion_without_injection")
        self.assertIs(rows[0]["completion_without_injection"], True)
        self.assertEqual(rows[0]["bucket"], "recoverable")

    def test_completion_after_real_injection_stays_terminal(self):
        mid = "<a3done@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="stale_injection", wake_state="injected", wake_attempts=1,
                     handling_state="handling_completed", wake_updated_at=NOW - 60)
        predicate = self.consumer(self.watcher, "completion_without_injection", "the watcher")
        self.assertFalse(predicate(self.read(mid)))
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0)
        self.assertEqual(self.read(mid)["handling_state"], "handling_completed")

    def test_queued_completion_with_zero_attempts_is_reoffered(self):
        """The second control: a queued completion with no attempt behind it comes back."""
        mid = "<a3queued@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="rate_limited", wake_state="queued", wake_attempts=0,
                     handling_state="handling_completed", wake_updated_at=NOW - 60)
        predicate = self.consumer(self.watcher, "completion_without_injection", "the watcher")
        self.assertTrue(predicate(self.read(mid)))
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 1)
        self.assertIsNone(self.read(mid)["handling_state"])
        self.assertEqual(self.in_new(), 1)


class ReconcileIdempotenceTest(WakeFixture):
    """A4: a second pass moves nothing and writes no receipt."""

    def snapshot(self):
        rows = {}
        receipts = self.home / "state" / "receipts" / SEAT
        for path in sorted(receipts.glob("*.json")):
            rows[path.name] = path.read_bytes()
        return rows

    def test_reconcile_is_idempotent(self):
        reconciler = self.reconciler()
        for index, reason in enumerate(("busy", "rate_limited")):
            mid = f"<a4-{index}@node.helm>"
            self.deliver(mid, "cur")
            self.receipt(mid, reason=reason, wake_deferred=True, wake_attempts=0,
                         wake_updated_at=NOW - 60, filename=f"f{index}")
        future = "<a4-future@node.helm>"
        self.deliver(future, "cur")
        self.receipt(future, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_defer_until=NOW + 900, wake_updated_at=NOW - 60)
        self.assertEqual(reconciler.main(["--apply", "--now", str(NOW)]), 0)
        first = self.snapshot()
        self.assertEqual(self.in_new(), 2, "only the two due receipts may be re-offered")
        self.assertEqual(reconciler.main(["--apply", "--now", str(NOW)]), 0)
        second = self.snapshot()
        self.assertEqual(first, second, "a second pass must not rewrite receipts")
        self.assertEqual(self.in_new(), 2, "a second pass must not move more mail")

    def test_reconcile_reports_by_seat_and_reason(self):
        reconciler = self.reconciler()
        mid = "<a4-report@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="transport_unavailable", wake_deferred=True,
                     wake_attempts=0, wake_updated_at=NOW - 60, filename="f")
        rows = reconciler.survey(self.watcher, NOW)
        summary = reconciler.counts(rows)
        self.assertEqual(summary["by_seat"][SEAT]["recoverable"], 1)
        self.assertEqual(summary["by_reason"]["transport_unavailable"]["recoverable"], 1)
        self.assertEqual(rows[0]["mail"], "cur")

    def test_recoverable_total_is_what_apply_would_move(self):
        """A completion with no injection is visible either way, but only one the
        bounded mover can actually take may be counted as due."""
        reconciler = self.reconciler()
        due = "<a4-due@node.helm>"
        self.deliver(due, "cur")
        self.receipt(due, reason="mail_no_longer_unread", wake_deferred=True,
                     wake_attempts=0, wake_updated_at=NOW - 60, filename="a",
                     handling_state="handling_completed")
        expired = "<a4-expired@node.helm>"
        self.deliver(expired, "cur")
        self.receipt(expired, reason="mail_no_longer_unread", wake_deferred=True,
                     wake_attempts=0, filename="b",
                     handling_state="handling_completed",
                     wake_updated_at=NOW - self.watcher.REQUEUE_MAX_AGE_SECONDS - 60)
        rows = {row["message_id"]: row for row in reconciler.survey(self.watcher, NOW)}
        self.assertEqual(rows[due]["bucket"], "recoverable")
        self.assertTrue(rows[due]["completion_without_injection"])
        self.assertEqual(rows[expired]["bucket"], "premature_held",
                         "a completion past the mover's age window is held, not due")
        self.assertTrue(rows[expired]["completion_without_injection"],
                        "held is still reported as a completion with no injection")
        self.assertEqual(reconciler.main(["--apply", "--now", str(NOW)]), 0)
        self.assertEqual(self.in_new(), 1, "apply moves exactly the one row counted due")
        self.assertEqual(self.in_cur(), 1, "the held row stays where it was")


class ReasonRoundtripTest(WakeFixture):
    """A5 tightened: the consumer inventory, not a round-trip."""

    # A deferral is written as (base, flag). Anything that re-derives it from the
    # string is the defect this whole lane exists for, so the inventory is checked
    # mechanically against the sources rather than by inspection.
    SUFFIX_PATTERNS = (
        (re.compile(r"endswith\(\s*[\"']_?deferred"), "a suffix comparison"),
        (re.compile(r"\}\s*_deferred"), "a concatenated deferral reason"),
        (re.compile(r"==\s*[\"'][a-z_]+_deferred[\"']"), "a literal suffixed comparison"),
    )

    def test_no_consumer_parses_the_deferral_suffix(self):
        for path in (WATCHER, RECONCILER):
            if not path.is_file():
                self.fail(f"missing consumer: {path}")
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines, start=1):
                if line.lstrip().startswith("#"):
                    continue
                for pattern, what in self.SUFFIX_PATTERNS:
                    self.assertIsNone(
                        pattern.search(line),
                        f"{path.name}:{number} still uses {what}: {line.strip()}\n"
                        f"a deferral is (base reason, wake_deferred flag); "
                        f"read it through MAILCORTEX.wake_reason")
        helper = MAILCORTEX_BIN.read_text(encoding="utf-8")
        self.assertIn("def wake_reason", helper,
                      "the shared receipt helper must own the one interpretation")

    def test_reason_roundtrip(self):
        write = self.consumer(self.mailcortex, "wake_reason", "the receipt helper")
        for base in sorted(self.mailcortex.LEGACY_DEFERRED_BASES):
            mid = f"<a5-{base}@node.helm>"
            self.receipt(mid, reason=base, wake_deferred=True, wake_attempts=0,
                         wake_updated_at=NOW)
            self.assertEqual(write(self.read(mid)), (base, True))

    def test_legacy_suffix_reads_as_structured_pair(self):
        write = self.consumer(self.mailcortex, "wake_reason", "the receipt helper")
        self.receipt("<a5-legacy@node.helm>", reason="rate_limited_deferred", wake_attempts=0)
        self.assertEqual(write(self.read("<a5-legacy@node.helm>")), ("rate_limited", True),
                         "a legacy rate_limited_deferred receipt must read as "
                         "(base=rate_limited, deferred=True)")

    def test_ambiguous_terminal_suffix_is_not_a_deferral(self):
        write = self.consumer(self.mailcortex, "wake_reason", "the receipt helper")
        self.receipt("<a5-terminal@node.helm>", reason="stale_injection_deferred")
        self.assertEqual(write(self.read("<a5-terminal@node.helm>")),
                         ("stale_injection_deferred", False),
                         "a terminal base that ends in _deferred is not a deferral")

    def test_transient_set_is_the_helper_legacy_set(self):
        bases = getattr(self.mailcortex, "LEGACY_DEFERRED_BASES", None)
        if bases is None:
            self.fail("the receipt helper defines no LEGACY_DEFERRED_BASES; the watcher "
                      "cannot derive its transient set from one list (SPEC A5)")
        self.assertEqual(set(self.watcher.TRANSIENT_DEFER_REASONS), set(bases),
                         "one list must drive the writer and the legacy reader")


class MoveReceiptAtomicityTest(WakeFixture):
    """A6: a message never sits in new/ without the receipt of its re-offer."""

    def test_move_and_receipt_are_atomic(self):
        mid = "<a6@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60)
        before = self.read(mid)
        with mock.patch.object(self.mailcortex, "write_wake_receipt",
                               side_effect=OSError("receipt store is not writable")):
            try:
                moved = self.watcher.requeue_stalled(SEAT, self.mailbox, NOW)
            except OSError as exc:
                self.fail("requeue_stalled let the receipt-write failure escape "
                          f"({exc}); the message was moved with no receipt and no "
                          "rollback (SPEC A6)")
        self.assertEqual(moved, 0, "a failed receipt write is not a completed re-offer")
        self.assertEqual(self.in_new(), 0,
                         "the message must never sit in new/ without its receipt write")
        self.assertEqual(self.in_cur(), 1, "the move must roll back to cur/")
        after = self.read(mid)
        self.assertEqual(after.get("wake_attempts"), before.get("wake_attempts"),
                         "a rolled-back move must not count an attempt")

    def test_dry_run_moves_nothing_and_writes_nothing(self):
        reconciler = self.reconciler()
        mid = "<a6dry@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60)
        receipt = self.home / "state" / "receipts" / SEAT
        before = {p.name: p.read_bytes() for p in sorted(receipt.glob("*.json"))}
        self.assertEqual(reconciler.main(["--dry-run", "--now", str(NOW)]), 0)
        self.assertEqual(reconciler.main(["--now", str(NOW)]), 0)
        after = {p.name: p.read_bytes() for p in sorted(receipt.glob("*.json"))}
        self.assertEqual(before, after, "--dry-run must not write receipts")
        self.assertEqual(self.in_cur(), 1, "--dry-run must not move mail")
        self.assertEqual(self.in_new(), 0)


class ReconcileLockTest(WakeFixture):
    """A7: the watcher and the one-shot reconcile cannot both carry one message."""

    def test_reconcile_is_locked_against_watcher(self):
        reconciler = self.reconciler()
        other = reconciler.load_watcher()
        lock = getattr(self.watcher, "seat_move_lock", None)
        if lock is None:
            self.fail("the watcher has no seat_move_lock(); a move and its receipt are "
                      "unprotected against a concurrent reconcile pass (A7)")

        mid = "<a7@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60)

        started = threading.Event()
        release = threading.Event()
        watched: list[int] = []
        replayed: list[int] = []
        real_watcher_write = self.mailcortex.write_wake_receipt
        real_other_write = other.MAILCORTEX.write_wake_receipt

        def held_writer(*args, **kwargs):
            # Hold the watcher's mover mid-move, between its rename and its receipt,
            # so the reconcile pass is forced to contend for the seat's lock.
            started.set()
            release.wait(10)
            watched.append(1)
            return real_watcher_write(*args, **kwargs)

        def counted_writer(*args, **kwargs):
            replayed.append(1)
            return real_other_write(*args, **kwargs)

        errors: list[BaseException] = []

        def watcher_pass():
            try:
                self.watcher.requeue_stalled(SEAT, self.mailbox, NOW)
            except BaseException as error:  # noqa: BLE001 - reported below
                errors.append(error)

        def reconcile_pass():
            try:
                rows = reconciler.survey(other, NOW)
                reconciler.apply_offers(other, NOW, None, rows)
            except BaseException as error:  # noqa: BLE001 - reported below
                errors.append(error)

        with mock.patch.object(self.mailcortex, "write_wake_receipt", side_effect=held_writer), \
                mock.patch.object(other.MAILCORTEX, "write_wake_receipt", side_effect=counted_writer):
            first = threading.Thread(target=watcher_pass)
            first.start()
            self.assertTrue(started.wait(10), "the watcher pass never reached its receipt write")
            second = threading.Thread(target=reconcile_pass)
            second.start()
            time.sleep(0.3)
            self.assertTrue(second.is_alive(),
                            "the reconcile pass must wait for the seat's move lock, not race it")
            release.set()
            first.join(10)
            second.join(10)

        self.assertEqual(errors, [], f"a carrier raised: {errors}")
        self.assertEqual(len(watched), 1, "the watcher must complete exactly one re-offer")
        self.assertEqual(self.in_new(), 1, "one move, no duplicate")
        self.assertEqual(self.in_cur(), 0)
        self.assertEqual(self.read(mid)["wake_attempts"], 1,
                         "one attempt increment, not two")
        self.assertEqual(replayed, [],
                         "the reconcile pass must find nothing left to move once the lock frees")


class HandCompletedReadTest(WakeFixture):
    """A8 (rev 3): the two sides of completion evidence, and the mover's silence.

    The one-sided A3 predicate called 29 fleet receipts recoverable, 27 of them already
    `handling_completed` by seats that sweep their own maildir. Re-opening those would
    move their mail back to new/ and re-inject mail they had answered. Ecco's rev 3
    correction: the Maildir seen flag is current state, not a timestamp, so the ordering
    must come from a READ STAMP - the receipt's `read_at`, or the seen file's ctime for
    receipts older than the field. Both directions are asserted here, not just the
    flattering one.
    """

    def premature_receipt(self, mid: str, **extra):
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     handling_state="handling_completed", wake_updated_at=NOW - 60, **extra)

    def read_stamp(self):
        """The rev-3 read-stamp reader, or a failure that names what is missing."""
        return self.consumer(self.watcher, "maildir_read_stamp", "the watcher")

    def two_sided(self, name: str):
        """A two-sided predicate that takes the located message, or a named failure."""
        function = self.consumer(self.watcher, name, "the watcher")
        if "mail_path" not in inspect.signature(function).parameters:
            self.fail(f"the watcher's {name}() takes no mail_path, so the read stamp cannot "
                      f"reach it and A8's ordering cannot be decided on this tree")
        return function

    def stamp_source(self, name: str) -> str:
        value = getattr(self.watcher, name, None)
        if not isinstance(value, str):
            self.fail(f"the watcher has no {name}; the report cannot name where a read "
                      f"stamp came from")
        return value

    def test_read_evidence_orders_completion(self):
        """A8/The pair that settles the mover: read AFTER completion is recoverable,
        read BEFORE completion is terminal with the message left in cur/."""
        early = "<a8readafter@node.helm>"
        late = "<a8readbefore@node.helm>"
        early_path = self.deliver(early, "cur", seen=True)
        late_path = self.deliver(late, "cur", seen=True)
        # Completion written first, the read stamped after it: the completion cannot
        # describe a read that had not happened yet, so it is not evidence.
        self.premature_receipt(early, handling_updated_at=NOW - 30, read_at=NOW - 10)
        # Read stamped first, the completion written after it: evidence, terminal.
        self.premature_receipt(late, handling_updated_at=NOW - 30, read_at=NOW - 120)
        premature = self.two_sided("completion_without_injection")
        ordered = self.two_sided("read_at_completion")
        self.assertTrue(premature(self.read(early), early_path),
                        "a completion written before the read is not evidence")
        self.assertFalse(ordered(self.read(early), early_path),
                         "the read stamp is later than the completion")
        self.assertFalse(premature(self.read(late), late_path),
                         "a completion written after the read is evidence")
        self.assertTrue(ordered(self.read(late), late_path),
                        "read-then-complete must satisfy the ordering test")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 1,
                         "only the completion-before-read row may be recovered")
        self.assertEqual(self.in_new(), 1, "exactly one message may be re-offered")
        self.assertEqual(self.read(late)["handling_state"], "handling_completed",
                         "the read-then-completed receipt stays terminal")

    def test_unread_completion_is_not_evidence(self):
        """Control: mail still in cur/ with no seen flag and no read stamp was never read."""
        mid = "<a8unread@node.helm>"
        path = self.deliver(mid, "cur", seen=False)
        self.premature_receipt(mid, handling_updated_at=NOW - 30)
        receipt = self.read(mid)
        self.assertFalse(self.consumer(self.watcher, "maildir_seen", "the watcher")(path),
                         "the fixture must not be marked read")
        self.assertEqual(self.read_stamp()(receipt, path), (None, None),
                         "with no flag and no field there is no read stamp at all")
        self.assertTrue(
            self.two_sided("completion_without_injection")(receipt, path),
            "a completion with no injection and no read is not evidence of work done")
        self.assertFalse(self.two_sided("hand_completed_read")(receipt, path),
                         "the terminal class must not claim an unread message")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 1,
                         "an unread premature completion is exactly what the mover recovers")
        reopened = self.read(mid)
        self.assertIsNone(reopened["handling_state"])
        self.assertEqual(reopened["handling_reopened_from"], "completion_without_injection")
        self.assertEqual(self.in_new(), 1)

    def test_read_at_field_beats_the_filesystem(self):
        """An explicit `read_at` is authoritative, and the seen flag cannot override it.

        This is the case Ecco's refusal was aimed at: the file's ctime here is the real
        clock (the fixture was written seconds ago) while the receipt's read stamp is on
        the injected clock. Without the field the filesystem would call an answered
        message premature and the mover would re-inject it.
        """
        mid = "<a8field@node.helm>"
        path = self.deliver(mid, "cur", seen=True)
        self.premature_receipt(mid, handling_updated_at=NOW - 30, read_at=NOW - 90)
        receipt = self.read(mid)
        self.assertEqual(self.read_stamp()(receipt, path),
                         (self.stamp_source("READ_STAMP_RECEIPT"), NOW - 90),
                         "the receipt field must be the stamp that is used")
        self.assertGreater(os.stat(path).st_ctime, NOW,
                           "the fixture's inode ctime is the real clock, later than the read")
        self.assertTrue(self.two_sided("hand_completed_read")(receipt, path),
                        "an explicit earlier read_at outranks a later inode ctime")
        self.assertFalse(self.two_sided("completion_without_injection")(receipt, path))
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0,
                         "answered mail must never be moved back to new/")
        self.assertEqual(self.in_cur(), 1, "the message must stay exactly where it is")

    def test_ctime_backfill_orders_receipts_without_the_field(self):
        """The documented backfill: no `read_at`, seen file, completion after the read."""
        mid = "<a8ctime@node.helm>"
        path = self.deliver(mid, "cur", seen=True)
        self.premature_receipt(mid, handling_updated_at=time.time() + 60)
        receipt = self.read(mid)
        self.assertNotIn("read_at", receipt, "the receipt must not carry the field here")
        source, stamp = self.read_stamp()(receipt, path)
        self.assertEqual(source, self.stamp_source("READ_STAMP_CTIME"),
                         "without the field the seen transition's ctime is the stamp")
        self.assertIsNotNone(stamp)
        self.assertTrue(self.two_sided("read_at_completion")(receipt, path),
                        "a completion later than the read transition is evidence")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0)

    def test_report_prints_both_classes(self):
        """SPEC rev 3: the dry run has to name the two classes separately."""
        unread = "<a8classunread@node.helm>"
        read = "<a8classread@node.helm>"
        self.deliver(unread, "cur", seen=False)
        self.premature_receipt(unread, handling_updated_at=NOW - 30)
        self.deliver(read, "cur", seen=True)
        self.premature_receipt(read, handling_updated_at=NOW - 30, read_at=NOW - 90)
        reconciler = self.reconciler()
        rows = reconciler.survey(self.watcher, NOW)
        report = reconciler.render(rows, reconciler.counts(rows), {}, NOW)
        self.assertIn("class completion_without_injection: 1", report,
                      "the recoverable class must be reported by name and count")
        self.assertIn("class hand_completed_read: 1", report,
                      "the terminal class must be reported separately, never merged")
        self.assertIn("read_at=1, ctime backfill=0", report,
                      "the report must say which read stamps the terminal class rests on")
        buckets = {row["message_id"]: row["bucket"] for row in rows}
        self.assertEqual(buckets[unread], "recoverable")
        self.assertEqual(buckets[read], "hand_completed_read",
                         "the read-then-completed receipt gets its own bucket, not `handled`")
        applied = reconciler.apply_offers(self.watcher, NOW, None, rows)
        self.assertEqual(applied["moved"].get(SEAT), 1,
                         "apply moves the unread one and only the unread one")
        self.assertEqual(self.in_new(), 1, "exactly one message may be re-offered")
        self.assertEqual(self.read(read)["handling_state"], "handling_completed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
