#!/usr/bin/env python3
#!/usr/bin/env python3
"""A1-A9 of ROOTS/MailCortex/wake-lane-defer-orphan/SPEC.md, revision 4.

The 30 Nov defect: requeue_with_attempts wrote `reason="<base>_deferred"` while
requeue_stalled compared bare reasons, so a deferred wake was invisible to the seat
(the mail was in cur/, the scan reads new/) and skipped by the recovery function. 383
fleet receipts, 48 of them in a day; one was an urgent relaunch that had to be done by
hand. Every test here fails on that code and passes on the fix.

Revision 2 adds Ecco's conditions: A6 the move and its receipt are atomic, A7 the
one-shot reconcile and the watcher cannot both carry the same message, A5 is a
consumer inventory (no suffix comparison anywhere) rather than a round-trip.

Revision 3 added A8 and made completion evidence two-sided: a completion with no
injected wake was evidence when the mail had been READ before it was completed, so
`read_at` (or the seen transition's ctime) ordered the two. Revision 4 replaces that
with Bunta's hard rule - ANY terminal receipt is final, and read evidence may only
suppress a re-injection and raise an alarm, never authorise one - so A3 asserts the
terminal rule with both controls, A8 asserts the recovery set as a SET of ids, and A9
asserts that a delivery records a claim instead of filing the seat's mail into cur/.
The lost-wake alarm and both crash windows of Bunta's ruling are tested here too.
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import inspect
import io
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

    def scan(self, adapter, now: float) -> int:
        """One watcher cycle over this seat, through the scan the daemon runs.

        The wake-stall alarm's two channels are stubbed here so a stalled fixture
        receipt raises its alarm into the void instead of mailing into the fixture
        mailbox; WakeStallAlarmTest patches the same names to observe them.
        """
        with mock.patch.object(self.watcher, "send_alarm_mail", return_value=True), \
                mock.patch.object(self.watcher, "operator_wake_alert", return_value=True):
            return self.watcher.scan_seats({"seats": {SEAT: dict(DELIVERY_RECORD)}}, adapter, now)

    def lost_wake_bound(self) -> float:
        """The stated lost-wake bound, or a failure that names what is missing."""
        value = getattr(self.watcher, "LOST_WAKE_SECONDS", None)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            self.fail("the watcher states no LOST_WAKE_SECONDS; rev 4 requires the bound "
                      "to be a named constant, not a magic number at the call site")
        return float(value)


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


class TerminalReceiptTest(WakeFixture):
    """A3 (Bunta, rev 4): ANY terminal receipt is final, whatever the read says.

    Rev 3 decided completion evidence two-sided - a completion written before the read
    was not evidence, so the mover re-opened it. Bunta overruled that with the fleet
    numbers in front of him: 27 of the 29 rows the two-sided predicate called
    recoverable were already answered, and re-opening them wakes a seat to answer a
    question it has answered. The receipt is the seat's own statement about its turn,
    and a classifier that cannot see that turn does not get to overrule it because it
    cannot see a read stamp.

    Read evidence did not vanish; it moved into turn_ran_since_delivery, where it can
    only suppress a re-injection and raise an alarm - never authorise one.
    """

    def terminal_states(self) -> frozenset:
        value = getattr(self.watcher, "TERMINAL_HANDLING_STATES", None)
        if not isinstance(value, frozenset):
            self.fail("the watcher has no TERMINAL_HANDLING_STATES; Bunta's hard rule "
                      "(SPEC rev 4) is not implemented on this tree")
        return value

    def due(self, mid: str, **extra):
        """A wake deferred while the seat was busy, with no attempt behind it."""
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60, **extra)

    def test_terminal_receipt_is_never_reinjected(self):
        """A3: completed, rejected and failed are all final, and none of them moves."""
        self.assertEqual(self.terminal_states(),
                         {"handling_completed", "handling_rejected", "handling_failed"},
                         "the terminal set is the schema's terminal handling states")
        self.assertNotIn("handling_deferred", self.terminal_states(),
                         "a deferred handling is not terminal: the seat has not finished")
        predicate = self.consumer(self.watcher, "recoverable_deferred_wake", "the watcher")
        for state in sorted(self.terminal_states()):
            mid = f"<a3-{state}@node.helm>"
            self.deliver(mid, "cur")
            self.due(mid, handling_state=state, handling_updated_at=NOW - 120,
                     read_at=NOW - 30)
            self.assertFalse(predicate(self.read(mid), NOW),
                             f"{state} must not be recoverable, whatever its read stamp")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0,
                         "the mover must move nothing for a terminal receipt")
        self.assertEqual(self.in_new(), 0)
        self.assertEqual(self.in_cur(), 3, "every terminal message stays exactly where it is")
        for state in sorted(self.terminal_states()):
            self.assertEqual(self.read(f"<a3-{state}@node.helm>")["handling_state"], state,
                             "the mover must not rewrite a terminal receipt")

    def test_completion_before_read_is_still_terminal(self):
        """The exact row rev 3 re-opened: completed, never injected, read afterwards."""
        mid = "<a3readafter@node.helm>"
        self.deliver(mid, "cur")
        self.due(mid, handling_state="handling_completed",
                 handling_updated_at=NOW - 120, read_at=NOW - 30)
        predicate = self.consumer(self.watcher, "recoverable_deferred_wake", "the watcher")
        self.assertFalse(predicate(self.read(mid), NOW),
                         "rev 4: a read stamp cannot overrule the seat's own completion")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 0,
                         "nothing may be re-offered to a seat that answered")
        reconciler = self.reconciler()
        rows = {row["message_id"]: row for row in reconciler.survey(self.watcher, NOW)}
        self.assertEqual(rows[mid]["bucket"], "premature_held",
                         "the report names it as completed while never injected")
        self.assertNotEqual(rows[mid]["bucket"], "recoverable",
                            "and never as a row the mover may take")

    def test_report_names_the_terminal_classes(self):
        """Rev 4: the dry run still names both settled shapes, and offers nothing."""
        unread = "<a3terminalunread@node.helm>"
        read = "<a3terminalread@node.helm>"
        self.deliver(unread, "cur", seen=False)
        self.due(unread, handling_state="handling_completed", handling_updated_at=NOW - 30)
        self.deliver(read, "cur", seen=True)
        self.receipt(read, wake_state="injected", reason="busy", wake_deferred=True,
                     wake_attempts=1, handling_state="handling_completed",
                     wake_updated_at=NOW - 60)
        reconciler = self.reconciler()
        rows = reconciler.survey(self.watcher, NOW)
        report = reconciler.render(rows, reconciler.counts(rows), {}, NOW)
        self.assertIn("class premature_held: 1", report,
                      "the completed-never-injected class is reported by name")
        self.assertIn("class terminal_read: 1", report,
                      "the read-then-settled class is reported by name, never merged")
        self.assertIn("recovery set (0): nothing is recoverable", report,
                      "the report prints the recovery SET, and it is empty")
        buckets = {row["message_id"]: row["bucket"] for row in rows}
        self.assertEqual(buckets[unread], "premature_held")
        self.assertEqual(buckets[read], "terminal_read")

    def test_unhandled_deferred_wake_is_still_recovered(self):
        """The control that stops A3 from passing by calling everything terminal."""
        mid = "<a3control@node.helm>"
        self.deliver(mid, "cur")
        self.receipt(mid, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60)
        predicate = self.consumer(self.watcher, "recoverable_deferred_wake", "the watcher")
        self.assertTrue(predicate(self.read(mid), NOW),
                        "an unhandled deferred wake is due, terminal rules or none")
        self.assertEqual(self.watcher.requeue_stalled(SEAT, self.mailbox, NOW), 1)
        self.assertEqual(self.in_new(), 1)
        self.assertEqual(self.read(mid)["wake_attempts"], 1,
                         "the re-offer counts exactly one attempt")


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
        """Only a row the bounded mover can actually take may be counted as due."""
        reconciler = self.reconciler()
        due = "<a4-due@node.helm>"
        self.deliver(due, "cur")
        self.receipt(due, reason="busy", wake_deferred=True,
                     wake_attempts=0, wake_updated_at=NOW - 60, filename="a")
        expired = "<a4-expired@node.helm>"
        self.deliver(expired, "cur")
        self.receipt(expired, reason="busy", wake_deferred=True,
                     wake_attempts=0, filename="b",
                     handling_state="handling_completed",
                     wake_updated_at=NOW - self.watcher.REQUEUE_MAX_AGE_SECONDS - 60)
        stale = "<a4-stale@node.helm>"
        self.deliver(stale, "cur")
        self.receipt(stale, reason="busy", wake_deferred=True, wake_attempts=0,
                     filename="c",
                     wake_updated_at=NOW - self.watcher.REQUEUE_MAX_AGE_SECONDS - 60)
        rows = {row["message_id"]: row for row in reconciler.survey(self.watcher, NOW)}
        self.assertEqual(rows[due]["bucket"], "recoverable")
        self.assertIsNone(rows[due].get("handling_state"),
                          "the due row is one nothing has answered")
        self.assertEqual(rows[expired]["bucket"], "premature_held",
                         "a completion is held by the hard rule, not by the mover's age window")
        self.assertEqual(rows[stale]["bucket"], "stale",
                         "an unanswered wake past the mover's age window is reported, not due")
        self.assertEqual(reconciler.main(["--apply", "--now", str(NOW)]), 0)
        self.assertEqual(self.in_new(), 1, "apply moves exactly the one row counted due")
        self.assertEqual(self.in_cur(), 2, "the held and aged-out rows stay where they were")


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


DELIVERY_RECORD = {
    "host": "kikin-kushi", "mailbox": "consorts/builder", "harness": "hermes",
    "transport": "hermes", "rate_limit_seconds": 0,
    "hermes_url": "http://127.0.0.1:9", "hermes_api_key_file": "/dev/null",
    "hermes_target": "builder",
}


class FakeTransport:
    """A transport that records what it was given, and can be told to fail."""

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.prompts: list[str] = []

    def resolve_idle_pane(self, record: dict) -> str:
        return "pane-1"

    def deliver(self, record: dict, pane_id: str, prompt: str, path=None):
        if self.error is not None:
            raise self.error
        self.prompts.append(prompt)
        return {"state": "accepted"}


class RecoverySetTest(WakeFixture):
    """A8 (Bunta, rev 4): the recovery set is asserted by id, not by a count.

    A count that matches a rule can hide a wrong member: 29 rows plus a rule that
    predicts 29 says nothing about WHICH 29. This fixture lays out the classes the live
    receipts actually contain - completed-never-injected, read-then-completed, rejected,
    failed, due, cooling off, exhausted, aged out, and a legacy suffixed deferral - and
    asserts the recovery set as a SET of message ids, then asserts that `--apply` moves
    exactly that set.

    The live counterpart - the pass run against a COPY of the fleet's receipts dir - is
    evidence in the handback rather than a fixture here: live receipts carry `pane_id`
    values that embed chat ids, and this repository is public. The copy is made with
    `cp -a` and the tool is pointed at it with MAILCORTEX_RUNTIME.
    """

    def test_recovery_set_is_exactly_the_unanswered(self):
        due = "<a8due@node.helm>"
        legacy = "<a8legacy@node.helm>"
        cooling = "<a8cooling@node.helm>"
        exhausted = "<a8exhausted@node.helm>"
        aged = "<a8aged@node.helm>"
        completed = "<a8completed@node.helm>"
        rejected = "<a8rejected@node.helm>"
        failed = "<a8failed@node.helm>"
        read_completed = "<a8readcompleted@node.helm>"
        for mid in (due, legacy, cooling, exhausted, aged, completed, rejected, failed):
            self.deliver(mid, "cur", seen=False)
        self.deliver(read_completed, "cur", seen=True)
        self.receipt(due, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - 60, filename="a")
        self.receipt(legacy, reason="busy_deferred", wake_attempts=1,
                     wake_updated_at=NOW - 60, filename="b")
        self.receipt(cooling, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_defer_until=NOW + 600, wake_updated_at=NOW - 60, filename="c")
        self.receipt(exhausted, reason="busy", wake_deferred=True,
                     wake_attempts=self.watcher.REQUEUE_MAX_ATTEMPTS,
                     wake_updated_at=NOW - 60, filename="d")
        self.receipt(aged, reason="busy", wake_deferred=True, wake_attempts=0,
                     wake_updated_at=NOW - self.watcher.REQUEUE_MAX_AGE_SECONDS - 60,
                     filename="e")
        self.receipt(completed, reason="busy", wake_deferred=True, wake_attempts=0,
                     handling_state="handling_completed", wake_updated_at=NOW - 60,
                     filename="f")
        self.receipt(rejected, reason="busy", wake_deferred=True, wake_attempts=0,
                     handling_state="handling_rejected", wake_updated_at=NOW - 60,
                     filename="g")
        self.receipt(failed, reason="busy", wake_deferred=True, wake_attempts=0,
                     handling_state="handling_failed", wake_updated_at=NOW - 60,
                     filename="h")
        self.receipt(read_completed, reason="busy", wake_deferred=True, wake_attempts=1,
                     wake_state="injected", handling_state="handling_completed",
                     wake_updated_at=NOW - 60, filename="i")
        reconciler = self.reconciler()
        rows = reconciler.survey(self.watcher, NOW)
        by_bucket: dict[str, set[str]] = {}
        for row in rows:
            by_bucket.setdefault(row["bucket"], set()).add(row["message_id"])
        self.assertEqual(by_bucket.get("recoverable"), {due, legacy},
                         "the recovery set is exactly the unanswered deferred wakes")
        for settled in (completed, rejected, failed, read_completed):
            self.assertNotIn(settled, by_bucket.get("recoverable", set()),
                             f"{settled} carries a terminal receipt and is not owed a wake")
        self.assertEqual(by_bucket.get("waiting_defer_until"), {cooling})
        self.assertEqual(by_bucket.get("exhausted"), {exhausted})
        self.assertEqual(by_bucket.get("stale"), {aged})
        report = reconciler.render(rows, reconciler.counts(rows), {}, NOW)
        self.assertIn(f"recovery set (2): {SEAT}:{due}, {SEAT}:{legacy}", report,
                      "the report prints the ids, not a count")
        applied = reconciler.apply_offers(self.watcher, NOW, None, rows)
        self.assertEqual(applied["moved"].get(SEAT), 2, "apply moves exactly the set reported")
        moved = {path.name.split(":2,", 1)[0] for path in (self.mailbox / "new").iterdir()}
        self.assertEqual(moved, {"1_a8due.kikin-kushi", "1_a8legacy.kikin-kushi"},
                         "and it moves exactly those two messages, nothing else")
        self.assertEqual(len(list((self.mailbox / "cur").iterdir())), 7,
                         "the settled and not-yet-due messages stay in cur/")
        for state_mid, state in ((completed, "handling_completed"),
                                 (rejected, "handling_rejected"),
                                 (failed, "handling_failed")):
            self.assertEqual(self.read(state_mid)["handling_state"], state,
                             "no settled receipt may be rewritten by the mover")


class LostWakeAlarmTest(WakeFixture):
    """Rev 4: a LOST wake is re-injected; a wake that was seen and ignored is an ALARM.

    Bunta split the old single "stale injection" case in two. No evidence that a turn
    ran means the wake was lost with the turn that carried it: re-inject it, bounded by
    the reattempt cap. Evidence that a turn ran while the mail stayed unhandled means
    the seat saw it and did not do the work: raise ONE alarm naming the seat and the
    id, never re-inject, at most once per message id.

    The bound is a stated number, so it is read from the module rather than restated:
    `LOST_WAKE_SECONDS` is what SPEC rev 4 asks the spec and the code to name.
    """

    def bound(self) -> float:
        return self.lost_wake_bound()

    def alarm_field(self) -> str:
        value = getattr(self.watcher, "LOST_WAKE_ALARM_FIELD", None)
        if not isinstance(value, str):
            self.fail("the watcher has no LOST_WAKE_ALARM_FIELD; the once-per-id alarm "
                      "guard is not implemented on this tree")
        return value

    def test_the_stated_bound_is_the_one_enforced(self):
        mid = "<a9bound@node.helm>"
        self.deliver(mid, "new", seen=False)
        bound = self.bound()
        stranded = self.consumer(self.watcher, "injection_stranded", "the watcher")
        self.receipt(mid, wake_state="injected", wake_attempts=1,
                     delivered_at=NOW - bound + 1, wake_updated_at=NOW - bound + 1)
        self.assertFalse(stranded(self.read(mid), NOW),
                         "inside the bound a delivered wake is not presumed lost")
        self.receipt(mid, wake_state="injected", wake_attempts=1,
                     delivered_at=NOW - bound - 1, wake_updated_at=NOW - bound - 1)
        self.assertTrue(stranded(self.read(mid), NOW),
                        "past the bound with no turn behind it the wake is lost")

    def test_no_turn_evidence_means_a_lost_wake(self):
        mid = "<a9lost@node.helm>"
        path = self.deliver(mid, "new", seen=False)
        self.receipt(mid, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600)
        turn = self.consumer(self.watcher, "turn_ran_since_delivery", "the watcher")
        self.assertFalse(turn(self.read(mid), path, NOW),
                         "nothing about this message says a seat turn ever touched it")

    def test_a_handling_transition_is_evidence_a_turn_ran(self):
        mid = "<a9handling@node.helm>"
        path = self.deliver(mid, "new", seen=False)
        self.receipt(mid, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600, handling_state="handling_deferred",
                     handling_updated_at=NOW - 1800)
        turn = self.consumer(self.watcher, "turn_ran_since_delivery", "the watcher")
        self.assertTrue(turn(self.read(mid), path, NOW),
                        "a deferred handling is the seat touching the receipt: a turn ran")
        self.assertNotIn("handling_deferred", getattr(self.watcher, "TERMINAL_HANDLING_STATES", ()),
                         "and it is still not terminal, so the wake stays unhandled")

    def test_a_read_after_delivery_is_evidence_and_a_read_before_is_not(self):
        """Read evidence is admitted in one direction only: after the wake landed."""
        after = "<a9readafter@node.helm>"
        before = "<a9readbefore@node.helm>"
        after_path = self.deliver(after, "cur", seen=True)
        before_path = self.deliver(before, "cur", seen=True)
        self.receipt(after, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600)
        self.receipt(before, wake_state="injected", delivered_at=NOW,
                     wake_updated_at=NOW, read_at=NOW - 600)
        turn = self.consumer(self.watcher, "turn_ran_since_delivery", "the watcher")
        self.assertTrue(turn(self.read(after), after_path, NOW),
                        "the seen transition is later than the delivery, so a turn ran")
        self.assertFalse(turn(self.read(before), before_path, NOW),
                         "a read stamped before the wake cannot be evidence about the wake")

    def test_one_alarm_per_message_id_and_never_a_reinjection(self):
        mid = "<a9alarm@node.helm>"
        self.deliver(mid, "cur", seen=True)
        self.receipt(mid, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600, handling_state="handling_deferred",
                     handling_updated_at=NOW - 1800)
        sent: list[dict] = []

        def notify(event: dict) -> bool:
            sent.append(event)
            return True

        alarm = self.consumer(self.watcher, "raise_lost_wake_alarm", "the watcher")
        field = self.alarm_field()
        self.assertTrue(alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW, notify=notify),
                        "a wake whose turn ran and left the mail unhandled raises an alarm")
        self.assertEqual(len(sent), 1)
        event = sent[0]
        self.assertEqual(event["kind"], "mail_wake_lost_unhandled")
        self.assertEqual(event["identity"]["agent"], SEAT, "the alarm names the seat")
        self.assertTrue(event["evidence"]["source_ref"].endswith(mid),
                        "and it names the message id it is about")
        self.assertEqual(self.read(mid)[field], NOW,
                         "the guard is recorded so no second alarm is raised")
        self.assertFalse(alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW + 60,
                               notify=notify),
                         "at most one alarm per message id")
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.in_cur(), 1, "an alarm never moves the mail")
        self.assertEqual(self.read(mid)["wake_state"], "injected",
                         "and never changes the wake state")

    def test_an_undelivered_alarm_is_retried_not_silenced(self):
        mid = "<a9alarmfail@node.helm>"
        self.deliver(mid, "cur", seen=True)
        self.receipt(mid, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600, handling_state="handling_deferred",
                     handling_updated_at=NOW - 1800)
        alarm = self.consumer(self.watcher, "raise_lost_wake_alarm", "the watcher")
        field = self.alarm_field()
        self.assertFalse(alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW,
                               notify=lambda event: False),
                         "a Herald that refuses the alarm has not alarmed anyone")
        self.assertNotIn(field, self.read(mid),
                         "the guard is spent only by an accepted alarm, so the next scan retries")

    def test_a_turn_that_ran_is_an_alarm_not_a_reinjection(self):
        """The whole rule, through the scan: handled-or-touched mail is never re-woken."""
        mid = "<a9scan@node.helm>"
        self.deliver(mid, "new", seen=False)
        self.receipt(mid, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600, handling_state="handling_deferred",
                     handling_updated_at=NOW - 1800)
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "herald_notify", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.scan(transport, NOW), 0,
                             "a wake whose turn ran must never be re-injected")
        self.assertEqual(transport.prompts, [], "nothing was delivered to the pane")


class DeliveryClaimTest(WakeFixture):
    """A9 (rev 4, Bunta's SHIP B) and the two crash windows he required tested.

    The watcher used to file a delivered message `new/ -> cur/`, which is the same
    invisible message by another door: `cur/` means the seat read it, so moving mail for
    a seat hides mail the model never opened. Rev 4 files nothing and records the claim
    instead - `delivered_at` plus the message id on the receipt, written temp-file-plus-
    rename - and the two crash windows are what that claim has to survive.
    """

    def receipt_dir(self) -> Path:
        return self.mailcortex.runtime_root() / "receipts" / SEAT

    def test_delivery_records_a_claim_and_moves_no_mail(self):
        mid = "<a9claim@node.helm>"
        path = self.deliver(mid, "new", seen=False)
        transport = FakeTransport()
        self.assertEqual(self.scan(transport, NOW), 1, "one message, one wake")
        self.assertEqual(len(transport.prompts), 1)
        self.assertTrue(path.is_file() and path.parent.name == "new",
                        "the delivered message stays in new/: the watcher never files it")
        self.assertEqual(self.in_new(), 1)
        self.assertEqual(self.in_cur(), 0, "cur/ means the seat read it, and nothing here did")
        receipt = self.read(mid)
        self.assertEqual(receipt["wake_state"], "injected")
        self.assertEqual(receipt["delivered_at"], NOW,
                         "the claim is delivered_at, on the injected clock")
        self.assertEqual(receipt["message_id"], mid, "and it carries the id it claims")
        self.assertEqual([p.name for p in self.receipt_dir().glob(".*.tmp")], [],
                         "the claim is written temp-file-plus-rename, so no partial receipt is visible")
        self.assertEqual(self.scan(FakeTransport(), NOW + 1), 0,
                         "a claimed wake is not offered again")

    def test_delivery_failed_is_retried_and_never_counted_as_delivered(self):
        mid = "<a9fail@node.helm>"
        self.deliver(mid, "new", seen=False)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.scan(FakeTransport(error=RuntimeError("provider 529")), NOW), 0)
        receipt = self.read(mid)
        self.assertEqual(receipt["wake_state"], "delivery_unknown",
                         "an unknown outcome is not a delivery")
        self.assertNotIn("delivered_at", receipt,
                         "state written with delivery failed never counts as delivered")
        self.assertEqual(self.in_new(), 1, "and the mail is not touched")
        self.watcher.clear_failure(SEAT)  # the failure backoff is another test's subject
        retry_at = NOW + self.lost_wake_bound() + 60
        self.assertEqual(self.scan(FakeTransport(), NOW + 60), 0,
                         "inside the bound an unknown delivery is not presumed lost")
        healthy = FakeTransport()
        self.assertEqual(self.scan(healthy, retry_at), 1, "the undelivered wake is retried")
        self.assertEqual(len(healthy.prompts), 1)
        retried = self.read(mid)
        self.assertEqual(retried["wake_state"], "injected")
        self.assertEqual(retried["delivered_at"], retry_at)
        self.assertEqual(retried["reinject_attempts"], 1,
                         "the retry is counted against the reattempt budget")

    def test_a_crash_before_the_claim_costs_at_most_one_duplicate(self):
        """The other window: the prompt landed and the process died before the claim.

        Nothing on disk says the wake was delivered, so the next cycle offers it once
        more. That duplicate is the crash's cost and it is bounded: the duplicate writes
        the claim, so the cycle after it offers nothing, and the handler dedupes the
        second copy by Message-ID.
        """
        mid = "<a9crash@node.helm>"
        self.deliver(mid, "new", seen=False)
        self.assertEqual(self.scan(FakeTransport(), NOW), 1)
        self.mailcortex.receipt_path(SEAT, mid).unlink()  # the claim never reached disk
        duplicate = FakeTransport()
        self.assertEqual(self.scan(duplicate, NOW + 60), 1, "one duplicate, not a silent orphan")
        self.assertEqual(len(duplicate.prompts), 1)
        third = FakeTransport()
        self.assertEqual(self.scan(third, NOW + 120), 0,
                         "the duplicate writes the claim, so it happens at most once")
        self.assertEqual(third.prompts, [])

    def test_a_receipt_stuck_at_injecting_is_presumed_lost(self):
        """The third crash point: the prompt is sent and the claiming write never runs.

        A receipt frozen at `injecting` names no delivery and blocks every later scan, so
        left alone it is the same orphan this lane exists to remove. Past the stated
        bound it is treated as a lost wake: one re-offer, counted.
        """
        mid = "<a9injecting@node.helm>"
        self.deliver(mid, "new", seen=False)
        self.receipt(mid, wake_state="injecting",
                     wake_updated_at=NOW - self.lost_wake_bound() - 60)
        stranded = self.consumer(self.watcher, "injection_stranded", "the watcher")
        self.assertTrue(stranded(self.read(mid), NOW),
                        "an `injecting` receipt past the bound is a lost wake, not a live one")
        transport = FakeTransport()
        self.assertEqual(self.scan(transport, NOW), 1, "so the next cycle offers it again")
        receipt = self.read(mid)
        self.assertEqual(receipt["wake_state"], "injected")
        self.assertEqual(receipt["delivered_at"], NOW)
        self.assertEqual(receipt["reinject_attempts"], 1,
                         "the re-offer is counted, so the budget is finite")


class DeferCapHelpers:
    """Named accessors and fixtures for the rev-5 cap, shared by both test classes."""

    def cap(self, name: str) -> int:
        value = getattr(self.watcher, name, None)
        if not isinstance(value, int) or isinstance(value, bool):
            self.fail(f"the watcher states no {name}; SPEC rev 5 requires the bound as a "
                      f"named constant, not a magic number at the call site")
        return value

    def field(self, name: str, subject: str) -> str:
        value = getattr(self.watcher, name, None)
        if not isinstance(value, str):
            self.fail(f"the watcher has no {name}; {subject} is not implemented on this tree")
        return value

    def offers_field(self) -> str:
        return self.field("WAKE_OFFERS_FIELD", "the monotonic offer count (A16)")

    def guard_field(self) -> str:
        return self.field("DEFER_CAP_ALARM_FIELD", "the one-alarm guard (A10)")

    def budget(self, remaining: int | None = None):
        cls = getattr(self.watcher, "DeferCapAlarmBudget", None)
        if cls is None:
            self.fail("the watcher has no DeferCapAlarmBudget; the per-scan alarm burst is "
                      "unbounded (A15)")
        return cls() if remaining is None else cls(remaining)

    def churning(self, mid: str, cycles: int = 5, offers: int | None = None,
                 folder: str = "new", **extra) -> str:
        """A receipt one refusal away from its next cool-off, at five spent cycles."""
        self.deliver(mid, folder, seen=folder == "cur")
        fields = {"reason": "busy", "wake_deferred": True,
                  "wake_attempts": self.watcher.REQUEUE_MAX_ATTEMPTS,
                  "defer_cycles": cycles, "filename": "fixture",
                  "wake_updated_at": NOW - 60}
        if offers is not None:
            fields[self.offers_field()] = offers
        fields.update(extra)
        self.receipt(mid, **fields)
        return mid

    def cool_off(self, mid: str, now: float = NOW, budget=None, record=None) -> int:
        """The one refusal that spends the budget and trips the cool-off."""
        return self.watcher.requeue_with_attempts(
            SEAT, mid, "busy", self.read(mid), now,
            record=DELIVERY_RECORD if record is None else record,
            alarm_budget=self.budget() if budget is None else budget)

    def all_receipts(self) -> list[dict]:
        directory = self.mailcortex.runtime_root() / "receipts" / SEAT
        return [json.loads(path.read_text()) for path in sorted(directory.glob("*.json"))]


class DeferCapTest(DeferCapHelpers, WakeFixture):
    """SPEC rev 5 (A10-A21): bound the churn without retiring live mail.

    The cool-off loop had no terminal outcome and no bound: `requeue_with_attempts`
    cooled a refused wake off for fifteen minutes, handed it a fresh attempt budget, and
    every cool-off also rewrote `wake_updated_at`, so the age bound never accumulated.
    Twenty-two fleet receipts sat at six or more cycles with no terminal handling state,
    one of them at twenty-five, all of it a working seat's unanswered mail.

    A terminal cap would consume that mail - it is the 18 Nov wedge with a new name - so
    the watcher path is capped twice instead and never retires anything: one alarm per
    message id at MAX_WAKE_OFFERS, and an offer rate that doubles per cycle from the sixth
    cycle to a twelve-hour ceiling. Most tests here drive the function boundary with the
    scan's own budget object, because a second watcher scan cannot re-trip the same receipt
    (the first cool-off hands it a fresh budget); the two that assert mail movement and the
    terminal-state control go through `scan_seats`, which is where a fleet would see it.
    """

    # -- A10 -------------------------------------------------------------
    def test_cap_raises_one_alarm(self):
        mid = self.churning("<a10@node.helm>", offers=self.cap("MAX_WAKE_OFFERS") - 1)
        sent: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.cool_off(mid), 0)
        self.assertEqual(len(sent), 1, "reaching the offer cap raises exactly one alarm")
        event = sent[0]
        self.assertEqual(event["kind"], "mail_wake_defer_exhausted")
        self.assertEqual(event["schema"], "timeark.fleet-incident.v1")
        self.assertEqual(event["identity"]["agent"], SEAT, "the alarm names the seat")
        self.assertTrue(event["evidence"]["source_ref"].endswith(mid),
                        "and names the full message id it is about")
        self.assertIn(str(self.cap("MAX_WAKE_OFFERS")), event["summary"],
                      "the event body carries the offer count a person has to read")
        self.assertIn("busy", event["summary"], "and the last reason")
        receipt = self.read(mid)
        self.assertEqual(receipt[self.guard_field()], NOW,
                         "the guard records the one alarm, on the injected clock")
        self.assertEqual(receipt["wake_state"], "queued",
                         "an alarm is a threshold, not a terminal transition")
        self.assertEqual(receipt["defer_cycles"], self.cap("MAX_DEFER_CYCLES"))
        self.assertEqual(receipt[self.offers_field()], self.cap("MAX_WAKE_OFFERS"),
                         "the offer count is stored, so the next scan reads it not derives it")
        self.assertEqual(receipt["wake_defer_until"],
                         NOW + self.watcher.DEFERRED_RETRY_SECONDS,
                         "the window at the cap is still the flat cool-off")
        self.assertEqual((self.in_new(), self.in_cur()), (1, 0),
                         "and no mail moved")

    # -- A10, once --------------------------------------------
    def test_cap_alarm_is_not_repeated(self):
        mid = self.churning("<a10b@node.helm>", offers=self.cap("MAX_WAKE_OFFERS") - 1)
        sent: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.cool_off(mid)
            self.receipt(mid, reason="busy", wake_deferred=True,
                         wake_attempts=self.watcher.REQUEUE_MAX_ATTEMPTS,
                         wake_updated_at=NOW + 1000)
            self.cool_off(mid, now=NOW + 1000)
        self.assertEqual(len(sent), 1, "at most one cap alarm per message id")
        self.assertEqual(self.read(mid)["defer_cycles"], self.cap("MAX_DEFER_CYCLES") + 1,
                         "the second cool-off still happens; only the alarm is spent")

        refused = self.churning("<a10c@node.helm>", offers=self.cap("MAX_WAKE_OFFERS") - 1)
        with mock.patch.object(self.watcher, "herald_notify", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            self.cool_off(refused)
        receipt = self.read(refused)
        self.assertNotIn(self.guard_field(), receipt,
                         "a refused Herald writes no guard, so the next scan retries")
        self.assertEqual(receipt["wake_state"], "queued",
                         "and the failed alarm never becomes a terminal state")
        retried: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: retried.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.receipt(refused, reason="busy", wake_deferred=True,
                         wake_attempts=self.watcher.REQUEUE_MAX_ATTEMPTS,
                         wake_updated_at=NOW + 2000)
            self.cool_off(refused, now=NOW + 2000)
        self.assertEqual(len(retried), 1, "the next scan retries instead of silencing it")
        self.assertEqual(self.read(refused)[self.guard_field()], NOW + 2000)

    # -- A15 / A21 -------------------------------------------------------
    def test_cap_alarm_burst_is_bounded(self):
        per_scan = self.cap("DEFER_CAP_ALARMS_PER_SCAN")
        ids = [self.churning(f"<a15burst{i}@node.helm>",
                            offers=self.cap("MAX_WAKE_OFFERS") - 1)
              for i in range(per_scan + 1)]
        sent: list[dict] = []
        scan_one = self.budget()
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            for mid in ids:  # scan one: ONE budget for the whole scan, not one per receipt
                self.cool_off(mid, budget=scan_one)
            self.assertEqual(len(sent), per_scan,
                             f"one scan raises at most {per_scan} cap alarms")
            first = {event["evidence"]["source_ref"].rsplit(":", 1)[-1] for event in sent}
            self.assertEqual(first, set(ids[:per_scan]),
                             "the first five in scan order are the ones raised")
            scan_two = self.budget()
            for mid in ids:  # scan two: a fresh budget, the guarded ones consume nothing
                self.receipt(mid, reason="busy", wake_deferred=True,
                             wake_attempts=self.watcher.REQUEUE_MAX_ATTEMPTS,
                             wake_updated_at=NOW + 100000)
                self.cool_off(mid, now=NOW + 100000, budget=scan_two)
        self.assertEqual(len(sent), per_scan + 1,
                         "the sixth is reached on the following scan rather than starved: a "
                         "guarded receipt consumes no scan budget")
        self.assertEqual(sent[-1]["evidence"]["source_ref"].rsplit(":", 1)[-1], ids[-1])

    # -- A11 / A20 -------------------------------------------------------
    def test_offer_rate_decays_and_ceils(self):
        window = self.consumer(self.watcher, "defer_next_window", "the watcher")
        base = self.watcher.DEFERRED_RETRY_SECONDS
        ceiling = self.cap("DEFERR_RETRY_CEILING_SECONDS")
        cap = self.cap("MAX_DEFER_CYCLES")
        self.assertEqual(window(cap), base, "at the cap the window is still the flat cool-off")
        self.assertEqual(window(cap + 1), base * 2, "one cycle past it, the window doubles")
        self.assertEqual(window(cap + 2), base * 4, "and doubles again")
        self.assertEqual(window(20), ceiling, "past twenty cycles it sits at the ceiling")
        self.assertEqual(window(60), ceiling, "and stays there however long a seat is away")
        self.assertEqual(ceiling, self.watcher.REQUEUE_MAX_AGE_SECONDS,
                         "the decay ceiling and the age bound read as one policy")
        for cycles in range(0, 60):
            self.assertLessEqual(window(cycles), ceiling)
            if cycles:
                self.assertGreaterEqual(window(cycles), window(cycles - 1),
                                        "the window never shrinks back")

        mid = self.churning("<a11@node.helm>", cycles=cap, offers=100)
        seen = []
        with mock.patch.object(self.watcher, "herald_notify", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            for step in range(3):
                at = NOW + step * 100000
                self.cool_off(mid, now=at)
                receipt = self.read(mid)
                seen.append((receipt["defer_cycles"], receipt[self.offers_field()],
                             round(receipt["wake_defer_until"] - at)))
                self.receipt(mid, reason="busy", wake_deferred=True,
                             wake_attempts=self.watcher.REQUEUE_MAX_ATTEMPTS,
                             wake_updated_at=at)
        self.assertEqual([row[0] for row in seen], [cap + 1, cap + 2, cap + 3],
                         "the cycle count is monotonic and never reset by the backoff")
        self.assertEqual([row[1] for row in seen], [101, 102, 103],
                         "and so is the offer count: the cool-off resets attempts, not offers")
        self.assertEqual([row[2] for row in seen], [1800, 3600, 7200],
                         "the window doubles once per cycle")

    def test_cap_boundary_at_47_48_and_49_offers(self):
        threshold = self.cap("MAX_WAKE_OFFERS")
        outcomes: dict[int, tuple[int, int, int, int]] = {}
        # The boundary is read on the count WRITTEN, so each case is seeded one offer short
        # of the count it will record: 46 stored becomes 47 written, and so on.
        for written in (threshold - 1, threshold, threshold + 1):
            mid = self.churning(f"<a20{written}@node.helm>", offers=written - 1)
            sent: list[dict] = []
            with mock.patch.object(self.watcher, "herald_notify",
                                   side_effect=lambda event: sent.append(event) or True), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.cool_off(mid)
            receipt = self.read(mid)
            self.assertEqual(receipt[self.offers_field()], written,
                             "the count recorded is the one this offer spends")
            outcomes[written] = (len(sent), receipt["defer_cycles"],
                                 receipt[self.offers_field()],
                                 round(receipt["wake_defer_until"] - NOW))
        self.assertEqual(outcomes[threshold - 1][0], 0,
                         f"{threshold - 1} offers is one short of the cap: no alarm")
        self.assertEqual(outcomes[threshold][0], 1, f"{threshold} offers IS the cap: one alarm")
        self.assertEqual(outcomes[threshold + 1][0], 1,
                         "a receipt that arrives past the cap still alarms, once")
        for written, (_sent, cycles, _offers, window) in outcomes.items():
            self.assertEqual(cycles, self.cap("MAX_DEFER_CYCLES"),
                             "the window's cycle count advances beside the offer count")
            self.assertEqual(window, self.watcher.DEFERRED_RETRY_SECONDS,
                             "at six cycles the elapsed bound is the stated flat cool-off, "
                             "derived rather than a fixed hour asserted as universal")

    # -- A18 -------------------------------------------------------------
    def test_legacy_receipts_are_backfilled(self):
        offers_of = self.consumer(self.watcher, "wake_offers_of", "the watcher")
        threshold = self.cap("MAX_WAKE_OFFERS")
        self.assertGreaterEqual(
            offers_of({"message_id": "<x>", "defer_cycles": 25, "wake_attempts": 0}),
            threshold,
            "a legacy receipt at 25 cycles arrives already over the threshold; a derivation "
            "that answered zero would make this round a no-op on exactly the live receipts "
            "it exists for")
        self.assertEqual(offers_of({"defer_cycles": 25, "wake_attempts": 8,
                                    self.offers_field(): 3}), 3,
                         "a stored count is believed, including a small one")
        self.assertEqual(offers_of({}), 0, "a receipt that has spent nothing has spent nothing")
        mid = self.churning("<a18@node.helm>", cycles=25, offers=None)
        sent: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.cool_off(mid)
        self.assertEqual(len(sent), 1,
                         "the 25-cycle row alarms on its first cool-off after landing")
        receipt = self.read(mid)
        self.assertGreaterEqual(receipt[self.offers_field()], threshold)
        self.assertEqual(receipt["wake_defer_until"], NOW + self.cap("DEFERR_RETRY_CEILING_SECONDS"),
                         "and its window is already at the ceiling")

    # -- A19 -------------------------------------------------------------
    def test_cap_atomicity_from_both_sides(self):
        mid = self.churning("<a19a@node.helm>", offers=self.cap("MAX_WAKE_OFFERS") - 1)
        before = self.mailcortex.receipt_path(SEAT, mid).read_bytes()
        order: list[str] = []
        sent: list[dict] = []

        def notify(event: dict) -> bool:
            order.append("notify")
            sent.append(event)
            return True

        def failing_write(*_args, **_kwargs):
            order.append("write")
            raise OSError("receipt store is not writable")

        with mock.patch.object(self.watcher, "herald_notify", side_effect=notify), \
                mock.patch.object(self.mailcortex, "write_wake_receipt",
                                  side_effect=failing_write), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(OSError):
                self.cool_off(mid)
        self.assertEqual(order, ["notify", "write"],
                         "the notification is attempted BEFORE the receipt write; writing "
                         "the receipt first is a refusal, not a variation (A17)")
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.mailcortex.receipt_path(SEAT, mid).read_bytes(), before,
                         "a failed write leaves no guard and no window on disk")
        self.assertEqual((self.in_new(), self.in_cur()), (1, 0), "and moves no mail")
        again: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: again.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.cool_off(mid)
        self.assertEqual(len(again), 1,
                         "the duplicate notification is permitted on the next scan")
        self.assertEqual(self.read(mid)[self.guard_field()], NOW,
                         "and the accepted write that follows spends the guard")
        third: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: third.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.receipt(mid, reason="busy", wake_deferred=True,
                         wake_attempts=self.watcher.REQUEUE_MAX_ATTEMPTS,
                         wake_updated_at=NOW + 3000)
            self.cool_off(mid, now=NOW + 3000)
        self.assertEqual(third, [], "but never a third: the guard is what halts the repeat")

        refused = self.churning("<a19b@node.helm>", offers=self.cap("MAX_WAKE_OFFERS") - 1)
        with mock.patch.object(self.watcher, "herald_notify", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            self.cool_off(refused)
        receipt = self.read(refused)
        self.assertNotIn(self.guard_field(), receipt,
                         "a refused notification writes nothing that claims an alarm")
        self.assertEqual(receipt["defer_cycles"], self.cap("MAX_DEFER_CYCLES"),
                         "while the cool-off and its window still land")

    # -- A12 -------------------------------------------------------------
    def test_terminal_handling_is_untouched_by_the_cap(self):
        mid = self.churning("<a12@node.helm>", cycles=99, offers=999,
                            handling_state="handling_completed",
                            handling_updated_at=NOW - 600)
        before = self.mailcortex.receipt_path(SEAT, mid).read_bytes()
        sent: list[dict] = []
        budget = self.budget()
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.cool_off(mid, budget=budget), 0)
        self.assertEqual(self.mailcortex.receipt_path(SEAT, mid).read_bytes(), before,
                         "a terminal receipt is byte-identical across the cap: no write at all")
        self.assertEqual(sent, [], "and no alarm: the cap never speaks for a settled receipt")
        self.assertEqual(budget.remaining, self.cap("DEFER_CAP_ALARMS_PER_SCAN"),
                         "nor does a settled receipt consume scan budget")

    # -- A14 -------------------------------------------------------------
    def test_transient_refusal_is_never_terminated(self):
        mid = self.churning("<a14@node.helm>", cycles=999, offers=9999)
        with mock.patch.object(self.watcher, "herald_notify", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            for step in range(2):
                transport = FakeTransport()
                transport.resolve_idle_pane = lambda record: None
                self.scan(transport, NOW + step * 200000)
                self.assertEqual(self.read(mid)["wake_state"], "queued",
                                 "a transient refusal at any cycle count stays queued")
        states = {receipt.get("wake_state") for receipt in self.all_receipts()}
        self.assertNotIn("observed", states,
                         "nothing on this path may write a terminal wake state (the 18 Nov rule)")
        reasons = {receipt.get("reason") for receipt in self.all_receipts()}
        self.assertNotIn("defer_exhausted", reasons,
                         "and the watcher never retires a lane's mail")
        self.assertEqual((self.in_new(), self.in_cur()), (1, 0),
                         "two scans and the mail is exactly where it started")

    # -- A13 -------------------------------------------------------------
    def test_cap_never_moves_mail(self):
        for index in range(3):
            self.churning(f"<a13mail{index}@node.helm>",
                         offers=self.cap("MAX_WAKE_OFFERS") - 1)
        self.deliver("<a13cur@node.helm>", "cur", seen=True)
        names = lambda folder: sorted(path.name.split(":2,", 1)[0]
                                      for path in (self.mailbox / folder).iterdir())
        before = (names("new"), names("cur"))
        with mock.patch.object(self.watcher, "herald_notify", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            for step in range(2):
                transport = FakeTransport()
                transport.resolve_idle_pane = lambda record: None
                self.scan(transport, NOW + step * 200000)
        after = (names("new"), names("cur"))
        self.assertEqual(before[0], after[0],
                         "the cap never moves a message into new/")
        self.assertEqual(before[1], after[1],
                         "and never moves one out of cur/: a seat's unread state is not a "
                         "scanner's to change")


class RetireExhaustedTest(DeferCapHelpers, WakeFixture):
    """The operator-only retirement: explicit, additive, and never a default."""

    def test_retire_exhausted_is_operator_only(self):
        reconciler = self.reconciler()
        capped = self.churning("<a22capped@node.helm>", cycles=9, offers=None,
                               folder="cur")
        fresh = self.churning("<a22fresh@node.helm>", cycles=1, offers=0, folder="cur")
        settled = self.churning("<a22settled@node.helm>", cycles=99, offers=999,
                                folder="cur", handling_state="handling_completed",
                                handling_updated_at=NOW - 600)
        directory = self.mailcortex.runtime_root() / "receipts" / SEAT
        before = {path.name: path.read_bytes() for path in sorted(directory.glob("*.json"))}
        self.assertNotEqual(reconciler.main(["--retire-exhausted", "--now", str(NOW)]), 0,
                            "--retire-exhausted is refused unless --apply is also given: "
                            "retiring a lane's mail is a decision, never a default")
        after = {path.name: path.read_bytes() for path in sorted(directory.glob("*.json"))}
        self.assertEqual(before, after, "a refused invocation writes nothing")
        rows = reconciler.survey(self.watcher, NOW)
        retired = reconciler.retire_exhausted(self.watcher, NOW)
        self.assertEqual(retired, {"retired": {SEAT: [capped]}},
                         "retirement reports the IDS, and retires exactly the capped receipt")
        self.assertIn(capped, reconciler.render(rows, reconciler.counts(rows),
                                                retired, NOW),
                      "and the report a person reads carries the id")
        state = self.read(capped)
        self.assertEqual(state["wake_state"], "observed",
                         "retirement uses the schema's existing terminal state")
        self.assertEqual(state["reason"], "defer_exhausted",
                         "with an additive reason: neither rejected nor failed, because those "
                         "are the seat's statement and this is the watcher's")
        self.assertEqual(self.read(settled)["handling_state"], "handling_completed",
                         "a settled receipt is never retired by a cap")
        self.assertEqual(self.read(fresh)["wake_state"], "queued",
                         "nor is anything below the cap")
        self.assertEqual((self.in_new(), self.in_cur()), (0, 3),
                         "and retirement moves no mail: all three stay in cur/")


class WakeLostHelpers(DeferCapHelpers):
    """Fixtures for a spent-reinjection wake, shared by the shape tests and the allowance tests.

    Shared rather than inherited through one test class: a control that has to exist for two
    properties must live in a helper, or the second class inherits the first's tests and the
    suite counts the same assertion twice - which reads as coverage and is not.
    """

    def spent(self, mid: str, **fields) -> str:
        self.deliver(mid, "new", seen=False)
        payload = {"wake_state": "injected", "delivered_at": NOW - 3600,
                   "wake_updated_at": NOW - 3600, "reinject_attempts": 2}
        payload.update(fields)
        self.receipt(mid, **payload)
        return mid

    def recoil(self):
        """The watcher's stated state name and guard, or a failure naming what is absent."""
        state = getattr(self.watcher, "WAKE_LOST_STATE", None)
        if not isinstance(state, str) or not state:
            self.fail("the watcher names no WAKE_LOST_STATE; the third terminal shape is "
                      "not implemented on this tree (Ecco's rev-5 blocker)")
        field = self.consumer(self.watcher, "LOST_WAKE_ALARM_FIELD", "the watcher")
        return state, field

    def allowance(self) -> int:
        return self.cap("DEFER_CAP_ALARMS_PER_SCAN")

    def scan_with(self, transport, now: float, sent: list[dict]):
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            return self.scan(transport, now)


class WakeLostTest(WakeLostHelpers, WakeFixture):
    """Rev 5b (Ecco, 2026-11-30 15:33): the THIRD terminal shape.

    A wake delivered, re-injected once, and never handled used to go silent: the re-offer
    predicate is false at the reattempt ceiling, so the receipt stayed `injected` forever,
    no alarm was reachable and the mail sat in new/. Hermes's own message was still sitting
    there 83 minutes after delivery when he measured it.

    The agreed shape is the smallest one that ends the silence: a wake-only terminal
    `wake_lost`, one `mail_wake_lost_unhandled` incident keyed (seat, message id), its
    guard written only after the notification is accepted, no third injection, and the
    mail left in new/. A terminal handling state still outranks all of it, and an answered
    mail is never swept up by it.
    """

    def spent(self, mid: str, **fields) -> str:
        self.deliver(mid, "new", seen=False)
        payload = {"wake_state": "injected", "delivered_at": NOW - 3600,
                   "wake_updated_at": NOW - 3600, "reinject_attempts": 2}
        payload.update(fields)
        self.receipt(mid, **payload)
        return mid

    def recoil(self):
        """The watcher's stated state name and guard, or a failure naming what is absent."""
        state = getattr(self.watcher, "WAKE_LOST_STATE", None)
        if not isinstance(state, str) or not state:
            self.fail("the watcher names no WAKE_LOST_STATE; the third terminal shape is "
                      "not implemented on this tree (Ecco's rev-5 blocker)")
        field = self.consumer(self.watcher, "LOST_WAKE_ALARM_FIELD", "the watcher")
        return state, field

    def spent(self, mid: str, **fields) -> str:
        self.deliver(mid, "new", seen=False)
        payload = {"wake_state": "injected", "delivered_at": NOW - 3600,
                   "wake_updated_at": NOW - 3600, "reinject_attempts": 2}
        payload.update(fields)
        self.receipt(mid, **payload)
        return mid

    def recoil(self):
        """The watcher's stated state name and guard, or a failure naming what is absent."""
        state = getattr(self.watcher, "WAKE_LOST_STATE", None)
        if not isinstance(state, str) or not state:
            self.fail("the watcher names no WAKE_LOST_STATE; the third terminal shape is "
                      "not implemented on this tree (Ecco's rev-5 blocker)")
        field = self.consumer(self.watcher, "LOST_WAKE_ALARM_FIELD", "the watcher")
        return state, field

    def test_spent_reinjection_settles_once_and_never_reinjects(self):
        state, field = self.recoil()
        mid = self.spent("<r5blost@node.helm>")
        sent: list[dict] = []

        def notify(event: dict) -> bool:
            sent.append(event)
            return True

        transport = FakeTransport()
        with mock.patch.object(self.watcher, "herald_notify", side_effect=notify), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.scan(transport, NOW), 0,
                             "a spent wake is settled, not re-offered")
            receipt = self.read(mid)
            self.assertEqual(receipt["wake_state"], state,
                             "the receipt is terminal on the wake lane")
            self.assertEqual(receipt["reason"], self.watcher.WAKE_LOST_REASON,
                             "with a reason of its own, not a handling verdict")
            self.assertIsNone(receipt.get("handling_state"),
                              "nothing is written as the seat's statement: it said nothing")
            self.assertEqual(receipt[field], NOW,
                             "the guard is written in the same receipt write as the state")
            self.assertEqual(len(sent), 1, "exactly one incident, never a burst")
            event = sent[0]
            self.assertEqual(event["kind"], "mail_wake_lost_unhandled",
                             "the kind that already existed is the kind used")
            self.assertEqual(event["identity"]["agent"], SEAT, "the incident names the seat")
            self.assertTrue(event["evidence"]["source_ref"].endswith(mid),
                            "and the message id a person can find")
            self.assertEqual(transport.prompts, [], "and there is no third injection")
            # A second scan finds a settled receipt and must do nothing at all.
            self.assertEqual(self.scan(transport, NOW + 60), 0)
            self.assertEqual(len(sent), 1, "one incident per message id, not one per scan")
            self.assertEqual(transport.prompts, [], "still no injection")
        self.assertEqual((self.in_new(), self.in_cur()), (1, 0),
                         "the mail stays in new/, where the seat finds its unread mail")

    def test_a_refused_herald_retries_instead_of_silencing(self):
        state, field = self.recoil()
        mid = self.spent("<r5bretry@node.helm>")
        before = self.read(mid)
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "herald_notify", return_value=False), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.scan(transport, NOW), 0)
        after = self.read(mid)
        self.assertEqual(after["wake_state"], "injected",
                         "a refused notification writes nothing: no state, no guard")
        self.assertNotIn(field, after,
                         "the guard is spent only by an accepted notification")
        self.assertEqual({k: after.get(k) for k in before},
                         {k: before.get(k) for k in before},
                         "the receipt a failed alarm leaves behind is the one it found")
        self.assertEqual(transport.prompts, [], "and a failed alarm never re-injects")
        sent: list[dict] = []
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.scan(transport, NOW + 60), 0)
        self.assertEqual(len(sent), 1, "the next scan raises the alarm it could not raise")
        self.assertEqual(self.read(mid)["wake_state"], state,
                         "and only then does the receipt settle")
        self.assertEqual(self.in_new(), 1, "mail never moved through any of it")

    def test_terminal_handling_and_answered_mail_are_never_settled_as_lost(self):
        """A12 before A10, and the mail-back control: the state is for silence, not for
        every receipt that happens to be past the reattempt ceiling."""
        handled = self.spent("<r5bhandled@node.helm>", handling_state="handling_completed",
                             handling_updated_at=NOW - 600)
        answered = self.spent("<r5banswered@node.helm>", reply_state="delivered")
        sent: list[dict] = []
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.scan(transport, NOW), 0)
        self.assertEqual(sent, [], "neither a settled receipt nor an answered one is an incident")
        for mid in (handled, answered):
            self.assertEqual(self.read(mid)["wake_state"], "injected",
                             f"{mid} keeps the wake state it had")
        self.assertEqual(self.read(handled)["handling_state"], "handling_completed",
                         "the seat's own verdict is untouched")

    def test_the_reconciler_names_the_shape_and_never_moves_it(self):
        state, _field = self.recoil()
        mid = self.spent("<r5breport@node.helm>")
        reconciler = self.reconciler()
        with mock.patch.object(self.watcher, "herald_notify", return_value=True), \
                contextlib.redirect_stderr(io.StringIO()):
            self.scan(FakeTransport(), NOW)
        receipt = self.read(mid)
        bucket, _reason = reconciler.classify(self.watcher, receipt, NOW)
        self.assertEqual(bucket, "wake_lost",
                         "a settled-to-lost row is named, not left in other")
        self.assertFalse(self.watcher.recoverable_deferred_wake(receipt, NOW),
                         "and the mover's own predicate can never re-offer it")
        self.assertIn("class wake_lost: 1", reconciler.render(
            [{"seat": SEAT, "message_id": mid, "bucket": bucket, "reason": None,
              "handling_state": None, "wake_state": state, "read_evidence": None,
              "read_at": None}],
            {"by_seat": {}, "by_reason": {}, "totals": {"wake_lost": 1}}, {}, NOW,
            watcher=self.watcher),
                      "the report says the shape by name")


class WakeIncidentAllowanceTest(WakeLostHelpers, WakeFixture):
    """Rev 5c (Ecco, 2026-11-30 16:46): one scan-wide allowance for ALL mail_wake incidents.

    Measured 2026-11-30 16:35 over the fleet's receipts: 490 spent-budget receipts, 282 of
    them with their mail still in new/. Unbudgeted, the first scan of the rev-5b build would
    raise 282 incidents in one pass - true, and unusable. The allowance is five for the
    whole scan and it is SHARED with the defer cap alarm rather than a second independent
    five, so no mix of the two shapes can exceed five.

    Deterministic precedence, and the order is the requirement: terminal handling first (a
    settled receipt never reaches the budget), then eligible settlements in receipt order. A
    receipt whose notification was accepted spends one; a guarded receipt spends none, so the
    tail advances instead of starving. A spent allowance writes no state and no guard, leaves
    the receipt injected, and the next scan settles it.
    """

    def spent_many(self, count: int, prefix: str = "r5c") -> list[str]:
        return [self.spent(f"<{prefix}-{n}@node.helm>") for n in range(count)]

    def test_five_per_scan_and_the_sixth_waits_for_the_next(self):
        state, field = self.recoil()
        allowance = self.allowance()
        mids = self.spent_many(allowance + 1)
        sent: list[dict] = []
        transport = FakeTransport()
        self.scan_with(transport, NOW, sent)
        self.assertEqual(len(sent), allowance,
                         "one scan raises no more incidents than the allowance")
        settled = [mid for mid in mids if self.read(mid)["wake_state"] == state]
        waiting = [mid for mid in mids if self.read(mid)["wake_state"] != state]
        self.assertEqual((len(settled), len(waiting)), (allowance, 1),
                         "five settle and exactly one is left for the next scan")
        self.assertNotIn(field, self.read(waiting[0]),
                         "a deferred settlement writes no guard: nothing was announced")
        self.assertEqual(transport.prompts, [], "and no receipt was re-injected while waiting")
        self.assertEqual(self.in_new(), len(mids), "no mail moved at any point")
        sent.clear()
        self.scan_with(transport, NOW + 60, sent)
        self.assertEqual(len(sent), 1, "the next scan settles the tail, one incident")
        self.assertEqual(self.read(waiting[0])["wake_state"], state,
                         "and only then is the sixth settled")
        self.assertTrue(all(self.read(mid)["wake_state"] == state for mid in mids),
                        "the backlog drains rather than being starved")

    def test_a_guarded_receipt_spends_no_allowance(self):
        """One more eligible receipt than the allowance, plus a guarded one.

        The counts are chosen so this bites on the unbudgeted tree: with allowance+1 fresh
        receipts, a settle path that ignores the budget raises allowance+1 incidents and
        settles the lot. Adding the guarded receipt is what proves it spent nothing - if it
        had, one fresh receipt would be left waiting.
        """
        state, field = self.recoil()
        allowance = self.allowance()
        guarded = self.spent("<r5c-guarded@node.helm>")
        self.receipt(guarded, wake_state="injected", delivered_at=NOW - 3600,
                     wake_updated_at=NOW - 3600, reinject_attempts=2, **{field: NOW - 30})
        mids = self.spent_many(allowance + 1, prefix="r5c-fresh")
        sent: list[dict] = []
        self.scan_with(FakeTransport(), NOW, sent)
        self.assertEqual(len(sent), allowance,
                         "the guarded receipt spends nothing, so the allowance is unspent for "
                         "the fresh ones and still stops one short of them all")
        subjects = [e["evidence"]["source_ref"] for e in sent]
        self.assertEqual(subjects.count(f"mailcortex:receipt:{guarded}"), 0,
                         "a guarded receipt is not the subject of any incident")
        self.assertEqual(self.read(guarded)["wake_state"], state,
                         "but it is still settled, with no second incident")
        settled_fresh = [mid for mid in mids if self.read(mid)["wake_state"] == state]
        waiting = [mid for mid in mids if self.read(mid)["wake_state"] != state]
        self.assertEqual((len(settled_fresh), len(waiting)), (allowance, 1),
                         "every unit of the allowance reached a fresh receipt")
        self.assertNotIn(field, self.read(waiting[0]), "the waiting receipt got no guard")

    def test_cap_and_lost_incidents_cannot_exceed_the_allowance_together(self):
        allowance = self.allowance()
        state, field = self.recoil()
        sent: list[dict] = []
        budget = self.budget()
        cap_receipts = [self.churning(f"<r5c-cap-{n}@node.helm>",
                                      offers=self.cap("MAX_WAKE_OFFERS") - 1)
                        for n in range(3)]
        with mock.patch.object(self.watcher, "herald_notify",
                               side_effect=lambda event: sent.append(event) or True), \
                contextlib.redirect_stderr(io.StringIO()):
            for mid in cap_receipts:
                self.cool_off(mid, budget=budget)
            spent_receipts = [f"<r5c-spent-{n}@node.helm>" for n in range(4)]
            for mid in spent_receipts:
                self.deliver(mid, "new", seen=False)
                self.receipt(mid, wake_state="injected", delivered_at=NOW - 3600,
                             wake_updated_at=NOW - 3600, reinject_attempts=2)
                self.watcher.settle_wake_lost(SEAT, DELIVERY_RECORD, mid, self.read(mid),
                                              NOW, budget=budget)
        self.assertEqual(len(sent), allowance,
                         "three cap alarms plus a settlement tail still total five incidents")
        settled = [mid for mid in spent_receipts if self.read(mid)["wake_state"] == state]
        self.assertEqual(len(settled), allowance - len(cap_receipts),
                         "the remainder of the allowance goes to the settlements")
        for mid in spent_receipts:
            if mid not in settled:
                self.assertNotIn(field, self.read(mid), "a receipt past the allowance gets nothing")
                self.assertEqual(self.read(mid)["wake_state"], "injected",
                                 "and stays injected for the next scan")


class WakeStallAlarmTest(WakeFixture):
    """2026-12-11: a mail whose wake never reached delivery raises ONE alarm.

    The 11:04-14:12 Auryn receipt (16 offers, 8 cool-offs, never attempted) and the
    two briefs that sat `busy` for over an hour while their seat read idle are the
    cases: the deferral machinery retries forever, which is right, but nothing
    told anyone.  The bound is the earlier of WAKE_ALARM_IDLE_STREAK consecutive
    refusals while the seat reads idle, or WAKE_ALARM_MAX_AGE_SECONDS from the
    first offer.  The alarm goes by MailCortex to the seat's coordinator and to
    the operator through lib/dotcortex/operator_alert.py (route() then send();
    only a "delivered" outcome counts - "rejected"/"failed:..."/None retry),
    names the seat, the message id, the age and the last refusal reasons, and is
    guarded once per message by WAKE_ALARM_FIELD.  A wake that finally lands
    after the alarm gets one WAKE_ALARM_DELIVERED_FIELD note.  Retrying never
    stops: the alarm changes no wake state and moves no mail.
    """

    def alarm_bound(self) -> float:
        value = getattr(self.watcher, "WAKE_ALARM_MAX_AGE_SECONDS", None)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            self.fail("the watcher states no WAKE_ALARM_MAX_AGE_SECONDS; the alarm bound "
                      "must be a named constant, not a magic number at the call site")
        return float(value)

    def alarm_streak(self) -> int:
        value = getattr(self.watcher, "WAKE_ALARM_IDLE_STREAK", None)
        if not isinstance(value, int) or isinstance(value, bool) or value < 2:
            self.fail("the watcher states no WAKE_ALARM_IDLE_STREAK; the idle-refusal arm "
                      "of the bound must be a named constant")
        return value

    def alarm_field(self) -> str:
        value = getattr(self.watcher, "WAKE_ALARM_FIELD", None)
        if not isinstance(value, str) or not value:
            self.fail("the watcher has no WAKE_ALARM_FIELD; the once-per-message alarm "
                      "guard is not implemented on this tree")
        return value

    def delivered_field(self) -> str:
        value = getattr(self.watcher, "WAKE_ALARM_DELIVERED_FIELD", None)
        if not isinstance(value, str) or not value:
            self.fail("the watcher has no WAKE_ALARM_DELIVERED_FIELD; the "
                      "'delivered after alarm' note is not implemented on this tree")
        return value

    def stalled(self, mid: str, reason: str, streak: int, age: float,
                wake_state: str = "queued", **extra) -> dict:
        self.deliver(mid, "new", seen=False)
        fields = {"reason": reason, "wake_attempts": streak,
                  "wake_first_offer_at": NOW - age, "wake_updated_at": NOW - 30,
                  "wake_refusal_streak": streak, "wake_last_refusal_reason": reason,
                  "wake_refusal_reasons": [reason] * streak}
        fields.update(extra)
        self.receipt(mid, wake_state=wake_state, **fields)
        return self.read(mid)

    def channels(self):
        sent = {"mail": [], "alert": []}

        def mail_send(seat, record, mid, receipt, now):
            sent["mail"].append((seat, mid))
            return True

        def alert(label, event, fields):
            sent["alert"].append((label, event, dict(fields)))
            return True

        return sent, mail_send, alert

    def test_the_bound_is_the_earlier_of_streak_while_idle_or_ten_minutes(self):
        self.assertEqual(self.alarm_bound(), 600.0,
                         "the age arm is ten minutes from the first offer: under the "
                         "15-minute first cool-off, so no mail can sit silently past it")
        self.assertEqual(self.alarm_streak(), 3,
                         "the idle arm is three consecutive refusals while the seat reads idle")
        due = self.consumer(self.watcher, "wake_alarm_due", "the watcher")
        receipt = self.stalled("<wa-bound@node.helm>", "busy", streak=1, age=599)
        self.assertFalse(due(receipt, NOW, seat_idle=False),
                         "inside both arms nothing is due, even idle")
        self.assertFalse(due(receipt, NOW, seat_idle=True),
                         "one refusal is not the streak, however idle the seat reads")
        receipt = self.stalled("<wa-bound2@node.helm>", "busy", streak=1, age=601)
        self.assertTrue(due(receipt, NOW, seat_idle=False),
                        "the age arm fires without any idle reading")
        receipt = self.stalled("<wa-bound3@node.helm>", "busy", streak=3, age=30)
        self.assertFalse(due(receipt, NOW, seat_idle=False),
                         "the streak arm needs the seat to read idle")
        self.assertTrue(due(receipt, NOW, seat_idle=True),
                        "three consecutive refusals while idle fire immediately")

    def test_busy_refusal_class_alarms_and_names_the_facts(self):
        mid = "<wa-busy@node.helm>"
        receipt = self.stalled(mid, "busy", streak=3, age=45)
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                    seat_idle=True, mail_send=mail_send, alert=alert),
                        "three busy refusals while the seat reads idle raise the alarm")
        self.assertEqual(sent["mail"], [(SEAT, mid)], "the alarm is mailed by MailCortex once")
        self.assertEqual(len(sent["alert"]), 1, "and sent to the operator once")
        fields = sent["alert"][0][2]
        self.assertEqual(fields.get("seat"), SEAT, "the alarm names the seat")
        self.assertEqual(fields.get("message_id"), mid, "and the message id")
        self.assertIn("age_minutes", fields, "and the age of the mail")
        self.assertIn("busy", str(fields.get("reasons", "")), "and the last refusal reasons")
        self.assertEqual(self.read(mid)[self.alarm_field()], NOW,
                         "the guard is recorded with the alarm")

    def test_screen_unknown_refusal_class_alarms(self):
        mid = "<wa-screen@node.helm>"
        receipt = self.stalled(mid, "screen-unknown", streak=3, age=20,
                               wake_error="Claude local authority returned status unknown")
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                    seat_idle=True, mail_send=mail_send, alert=alert),
                        "a screen-unknown refusal is a refusal class of its own")
        self.assertIn("screen-unknown", str(sent["alert"][0][2].get("reasons", "")))

    def test_not_admitted_refusal_class_alarms(self):
        mid = "<wa-nadm@node.helm>"
        receipt = self.stalled(mid, "not-admitted", streak=3, age=20,
                               wake_error="Prompt prompt not admitted: busy")
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                    seat_idle=True, mail_send=mail_send, alert=alert),
                        "a not-admitted refusal is a refusal class of its own")
        self.assertIn("not-admitted", str(sent["alert"][0][2].get("reasons", "")))

    def test_age_arm_alarms_without_an_idle_reading(self):
        mid = "<wa-age@node.helm>"
        receipt = self.stalled(mid, "busy", streak=1, age=self.alarm_bound() + 1)
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                    seat_idle=False, mail_send=mail_send, alert=alert),
                        "ten minutes from the first offer alarms even if the seat reads busy")
        self.assertEqual(len(sent["mail"]), 1)

    def test_nothing_inside_the_bound_and_no_guard_is_written(self):
        mid = "<wa-calm@node.helm>"
        receipt = self.stalled(mid, "busy", streak=1, age=60)
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertFalse(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                     seat_idle=False, mail_send=mail_send, alert=alert))
        self.assertEqual(sent, {"mail": [], "alert": []})
        self.assertNotIn(self.alarm_field(), self.read(mid))

    def test_delivered_or_terminally_handled_mail_never_alarms(self):
        due = self.consumer(self.watcher, "wake_alarm_due", "the watcher")
        injected = self.stalled("<wa-inj@node.helm>", "busy", streak=9, age=9999,
                                wake_state="injected", delivered_at=NOW - 9999)
        self.assertFalse(due(injected, NOW, seat_idle=True),
                         "a wake that reached delivery is not a stall")
        handled = self.stalled("<wa-done@node.helm>", "busy", streak=9, age=9999,
                               handling_state="handling_completed",
                               handling_updated_at=NOW - 30)
        self.assertFalse(due(handled, NOW, seat_idle=True),
                         "a terminal handling state is not a stall")

    def test_the_alarm_mail_goes_to_the_coordinator_not_the_stalled_seat(self):
        receipt = self.stalled("<wa-to@node.helm>", "busy", streak=3, age=45)
        record = dict(DELIVERY_RECORD, mailbox="consorts/builder")
        with mock.patch.object(self.watcher.MAILCORTEX, "deliver") as deliver:
            self.assertTrue(self.watcher.send_alarm_mail(
                SEAT, record, "<wa-to@node.helm>", receipt, NOW))
        self.assertEqual(deliver.call_args.args[0].to, "auryn@kikin.helm",
                         "a stalled seat cannot be told by mail that it is stalled")

    def test_exactly_one_alarm_per_message(self):
        mid = "<wa-once@node.helm>"
        receipt = self.stalled(mid, "busy", streak=3, age=45)
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                    seat_idle=True, mail_send=mail_send, alert=alert))
        self.assertFalse(raise_alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW + 60,
                                     seat_idle=True, mail_send=mail_send, alert=alert),
                         "a guarded receipt never alarms again")
        self.assertEqual(len(sent["mail"]), 1)
        self.assertEqual(len(sent["alert"]), 1)
        self.assertEqual(self.in_new(), 1, "the alarm moves no mail")
        self.assertEqual(self.read(mid)["wake_state"], "queued",
                         "and changes no wake state: retrying never stops")

    def test_a_refused_alarm_is_retried_not_silenced(self):
        mid = "<wa-retry@node.helm>"
        receipt = self.stalled(mid, "busy", streak=3, age=45)
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.assertFalse(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                     seat_idle=True,
                                     mail_send=lambda *a: False,
                                     alert=lambda *a: False),
                         "neither channel accepting means nobody was alarmed")
        self.assertNotIn(self.alarm_field(), self.read(mid),
                         "so the next scan retries the alarm")
        sent, mail_send, alert = self.channels()
        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW + 2,
                                    seat_idle=True, mail_send=mail_send, alert=alert))
        self.assertEqual(self.read(mid)[self.alarm_field()], NOW + 2)

    def test_operator_alert_outcome_must_be_delivered(self):
        alert_fn = self.consumer(self.watcher, "operator_wake_alert", "the watcher")

        class FakeAlertModule:
            def __init__(self, outcome, routed=True):
                self.outcome = outcome
                self.routed = routed
                self.calls = []

            def route(self):
                return ("token", "chat") if self.routed else None

            def messages(self, label, event, fields, channel, session):
                return "marked", "plain"

            def send(self, target, text, ledger, label, event, plain=None):
                self.calls.append((target, text, label, event))
                return self.outcome

        import pathlib
        ledger = pathlib.Path(self.home / "alerts.jsonl")
        none_module = FakeAlertModule(None)
        self.assertFalse(alert_fn(SEAT, "mailcortex-wake-stalled", {"seat": SEAT},
                                  alert_module=none_module, ledger=ledger),
                         "send() returning None is a swallowed failure, not a delivery: "
                         "the alarm must be retried, never recorded as delivered")
        self.assertEqual(len(none_module.calls), 1, "route() then send(), once")
        delivered_module = FakeAlertModule("delivered")
        self.assertTrue(alert_fn(SEAT, "mailcortex-wake-stalled", {"seat": SEAT},
                                 alert_module=delivered_module, ledger=ledger),
                        "the newer send() returns 'delivered' on success")
        rejected_module = FakeAlertModule("rejected")
        self.assertFalse(alert_fn(SEAT, "mailcortex-wake-stalled", {"seat": SEAT},
                                  alert_module=rejected_module, ledger=ledger),
                         "an explicit refusal is not a delivered alarm and is retried")
        unrouted = FakeAlertModule(None, routed=False)
        self.assertTrue(alert_fn(SEAT, "mailcortex-wake-stalled", {"seat": SEAT},
                                 alert_module=unrouted, ledger=ledger),
                        "no route on this host: the mail channel carries the alarm and the "
                        "guard may still be written, with the gap on stderr")
        self.assertEqual(len(unrouted.calls), 0, "route() is consulted before send()")

    def test_delivered_after_alarm_is_noted_exactly_once(self):
        mid = "<wa-note@node.helm>"
        self.stalled(mid, "busy", streak=3, age=45)
        sent, mail_send, alert = self.channels()
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        raise_alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW,
                    seat_idle=True, mail_send=mail_send, alert=alert)
        note_fields = self.consumer(self.watcher, "delivered_after_alarm_fields", "the watcher")
        old = self.read(mid)
        fields = note_fields(old, NOW + 120)
        self.assertEqual(fields, {}, "a wake that is still queued gets no note")
        self.mailcortex.write_wake_receipt(SEAT, mid, "injected", filename="f",
                                           delivered_at=NOW + 120, wake_updated_at=NOW + 120)
        fields = note_fields(self.read(mid), NOW + 120)
        self.assertEqual(fields, {self.delivered_field(): NOW + 120},
                         "the wake that finally lands after the alarm is noted once")
        self.mailcortex.write_wake_receipt(SEAT, mid, "injected", filename="f",
                                           delivered_at=NOW + 120, wake_updated_at=NOW + 121,
                                           **fields)
        self.assertEqual(note_fields(self.read(mid), NOW + 122), {},
                         "the note is not written twice")

    def test_scan_raises_the_alarm_for_a_deferred_stalled_mail(self):
        """The alarm is evaluated before the cool-off skip, or a 12 h window hides it."""
        mid = "<wa-scan@node.helm>"
        receipt = self.stalled(mid, "busy", streak=3, age=45,
                               wake_defer_until=NOW + 3600, wake_deferred=True)
        sent, mail_send, alert = self.channels()
        self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        self.consumer(self.watcher, "maybe_raise_wake_alarm", "the watcher")
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "send_alarm_mail", side_effect=mail_send), \
                mock.patch.object(self.watcher, "operator_wake_alert", side_effect=alert), \
                contextlib.redirect_stderr(io.StringIO()):
            self.watcher.scan_seats({"seats": {SEAT: dict(DELIVERY_RECORD)}}, transport, NOW)
        self.assertEqual(sent["mail"], [(SEAT, mid)],
                         "one scan mails the coordinator about the stalled wake")
        self.assertEqual(len(sent["alert"]), 1)
        self.assertEqual(self.read(mid)[self.alarm_field()], NOW, "guarded in the scan")
        self.assertEqual(transport.prompts, [],
                         "the cool-off still holds: the wake is not offered inside its window")
        self.assertEqual(self.read(mid)["wake_state"], "queued",
                         "and the mail stays queued: retrying never stops")

    def test_the_alarm_mail_itself_is_never_woken(self):
        mid = "<wa-self@node.helm>"
        path = self.mailbox / "new" / "1_waself.kikin-kushi"
        path.write_text(
            "From: mailcortex@kikin.helm\nTo: builder@kikin.helm\n"
            "Subject: [mailcortex-alarm] seat builder: wake undelivered\n"
            f"Message-ID: {mid}\nDate: Mon, 30 Nov 2026 03:00:00 +1100\n\nbody\n",
            encoding="utf-8")
        transport = FakeTransport()
        with contextlib.redirect_stderr(io.StringIO()):
            self.scan(transport, NOW)
        self.assertEqual(transport.prompts, [],
                         "an alarm notice is filed observed, never woken")
        receipt = self.read(mid)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.get("reason"), "alarm_notice")

    def test_parked_channel_trial_seat_is_valid_and_never_woken(self):
        """Part B registry delta: parked auryn keeps her spool and is never typed into."""
        load_registry = self.consumer(self.watcher, "load_registry", "the watcher")
        record = {
            "host": "kikin-kushi", "mailbox": "consorts/auryn", "harness": "claude",
            "transport": "claude-local", "rate_limit_seconds": 0,
            "claude_target": {"tmux_socket": "/tmp/sock", "tmux_session": "s",
                              "runtime_dir": "/run/user/1000"},
            "parked": True,
            "parked_reason": "mailcortex-channel trial: wakes arrive as channel events",
        }
        registry_path = self.home / "seats.json"
        registry_path.write_text(json.dumps(
            {"schema": "mailcortex.seats.v1", "host": "kikin-kushi",
             "seats": {"auryn": record}}), encoding="utf-8")
        registry_path.chmod(0o600)
        loaded = load_registry(registry_path, "kikin-kushi")
        self.assertIn("auryn", loaded["seats"],
                      "the parked channel-trial entry is schema-legal as written")
        auryn_mailbox = self.home / "Mail" / "consorts" / "auryn"
        for sub in ("new", "cur", "tmp"):
            (auryn_mailbox / sub).mkdir(parents=True, exist_ok=True)
        (auryn_mailbox / "new" / "1_trial.kikin-kushi").write_text(
            mail_file("<trial@node.helm>"), encoding="utf-8")
        transport = FakeTransport()
        with contextlib.redirect_stderr(io.StringIO()):
            count = self.watcher.scan_seats({"seats": {"auryn": record}}, transport, NOW)
        self.assertEqual(count, 0)
        self.assertEqual(transport.prompts, [],
                         "a parked seat is never woken: the channel owns delivery now")


class WakeStallAlarmReviewTest(WakeFixture):
    """2026-12-12 Codex review of the wake-stall alarm: five findings, one test each.

    F1 a partially delivered alarm must resend only the failed channel; F2 an
    operator_alert send() outcome of None/"rejected"/"failed:..." is not a
    delivered alarm (and send() itself must return its outcome); F3 the
    PromptNotAdmittedError path must record first-offer/streak so the bound can
    fire through the real refusal path; F4 an alarm and a delivery in the SAME
    scan must still write the one 'delivered after alarm' note; F5 the
    WAKE_ALARMS_PER_SCAN budget is per watcher scan, not per seat.  Every channel
    is stubbed or mocked: nothing mails, pages, or touches a live route, mailbox,
    receipt or registry outside the temp HOME.
    """

    def mail_field(self) -> str:
        return getattr(self.watcher, "WAKE_ALARM_MAIL_FIELD", "wake_alarm_mail_at")

    def alert_field(self) -> str:
        return getattr(self.watcher, "WAKE_ALARM_ALERT_FIELD", "wake_alarm_alert_at")

    def alarm_field(self) -> str:
        value = getattr(self.watcher, "WAKE_ALARM_FIELD", None)
        if not isinstance(value, str) or not value:
            self.fail("the watcher has no WAKE_ALARM_FIELD; the once-per-message alarm "
                      "guard is not implemented on this tree")
        return value

    def delivered_field(self) -> str:
        value = getattr(self.watcher, "WAKE_ALARM_DELIVERED_FIELD", None)
        if not isinstance(value, str) or not value:
            self.fail("the watcher has no WAKE_ALARM_DELIVERED_FIELD; the "
                      "'delivered after alarm' note is not implemented on this tree")
        return value

    def stalled(self, mid: str, reason: str, streak: int, age: float,
                wake_state: str = "queued", **extra) -> dict:
        self.deliver(mid, "new", seen=False)
        fields = {"reason": reason, "wake_attempts": streak,
                  "wake_first_offer_at": NOW - age, "wake_updated_at": NOW - 30,
                  "wake_refusal_streak": streak, "wake_last_refusal_reason": reason,
                  "wake_refusal_reasons": [reason] * streak}
        fields.update(extra)
        self.receipt(mid, wake_state=wake_state, **fields)
        return self.read(mid)

    def channels(self):
        sent = {"mail": [], "alert": []}

        def mail_send(seat, record, mid, receipt, now):
            sent["mail"].append((seat, mid))
            return True

        def alert(label, event, fields):
            sent["alert"].append((label, event, dict(fields)))
            return True

        return sent, mail_send, alert

    def test_f1_partial_delivery_resends_only_the_failed_channel(self):
        mid = "<rev-partial@node.helm>"
        receipt = self.stalled(mid, "busy", streak=3, age=45)
        raise_alarm = self.consumer(self.watcher, "raise_wake_alarm", "the watcher")
        sent = {"mail": [], "alert": []}

        def mail_ok(seat, record, m, r, now):
            sent["mail"].append(m)
            return True

        def alert_refused(label, event, fields):
            sent["alert"].append(label)
            return False

        self.assertFalse(raise_alarm(SEAT, DELIVERY_RECORD, mid, receipt, NOW,
                                      seat_idle=True, mail_send=mail_ok, alert=alert_refused),
                         "one channel refusing means the alarm is not raised yet")
        after = self.read(mid)
        self.assertIn(self.mail_field(), after,
                      "the channel that accepted is recorded per-channel")
        self.assertNotIn(self.alarm_field(), after,
                         "but the once-per-message guard waits for both channels")

        def alert_ok(label, event, fields):
            sent["alert"].append(label)
            return True

        self.assertTrue(raise_alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW + 5,
                                   seat_idle=True, mail_send=mail_ok, alert=alert_ok),
                        "the retry completes the alarm once the second channel accepts")
        self.assertEqual(sent["mail"], [mid],
                         "the channel that already accepted is never resent")
        self.assertEqual(sent["alert"], [SEAT, SEAT], "only the failed channel is retried")
        self.assertEqual(self.read(mid)[self.alarm_field()], NOW + 5,
                         "the guard lands once both channels have accepted")
        self.assertFalse(raise_alarm(SEAT, DELIVERY_RECORD, mid, self.read(mid), NOW + 10,
                                      seat_idle=True, mail_send=mail_ok, alert=alert_ok),
                         "and the message never alarms again")
        self.assertEqual(sent["mail"], [mid])
        self.assertEqual(len(sent["alert"]), 2)

    def test_f2_operator_alert_send_failure_is_not_delivered(self):
        alert_fn = self.consumer(self.watcher, "operator_wake_alert", "the watcher")

        class FakeAlertModule:
            def __init__(self, outcome):
                self.outcome = outcome
                self.calls = 0

            def route(self):
                return ("token", "chat")

            def messages(self, label, event, fields, channel, session):
                return "marked", "plain"

            def send(self, target, text, ledger, label, event, plain=None):
                self.calls += 1
                return self.outcome

        import pathlib
        ledger = pathlib.Path(self.home / "alerts.jsonl")
        for refused in (None, "rejected", "failed:URLError"):
            module = FakeAlertModule(refused)
            self.assertFalse(alert_fn(SEAT, "mailcortex-wake-stalled", {"seat": SEAT},
                                      alert_module=module, ledger=ledger),
                             f"send() returning {refused!r} is not a delivered alarm: "
                             "the next scan must retry it")
            self.assertEqual(module.calls, 1)
        delivered = FakeAlertModule("delivered")
        self.assertTrue(alert_fn(SEAT, "mailcortex-wake-stalled", {"seat": SEAT},
                                 alert_module=delivered, ledger=ledger),
                        "only an explicit 'delivered' counts as delivered")

    def test_f2_operator_alert_send_returns_its_outcome(self):
        path = ROOT / "all/.local/lib/dotcortex/operator_alert.py"
        self.assertTrue(path.is_file(), "operator_alert.py is tangled in the lib beside the watcher")
        loader = importlib.machinery.SourceFileLoader(f"operator_alert_review_{id(self)}",
                                                       str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        ledger = self.home / "alerts.jsonl"

        class OkResponse:
            status = 200

            def read(self):
                return b'{"ok": true}'

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with mock.patch.object(module.urllib.request, "urlopen", return_value=OkResponse()):
            outcome = module.send(("token", "chat"), "text", ledger, SEAT,
                                  "mailcortex-wake-stalled", "plain")
        self.assertEqual(outcome, "delivered",
                         "send() must return its outcome so a failure is never read as success")
        with mock.patch.object(module.urllib.request, "urlopen",
                               side_effect=OSError("dead route")):
            outcome = module.send(("token", "chat"), "text", ledger, SEAT,
                                  "mailcortex-wake-stalled", "plain")
        self.assertTrue(str(outcome).startswith("failed:"),
                        "a transport failure is reported as failed:..., not swallowed into None")

    def test_f3_prompt_not_admitted_refusals_reach_the_alarm_bound(self):
        mid = "<rev-nadm@node.helm>"
        self.deliver(mid, "new", seen=False)
        transport = FakeTransport(self.watcher.PromptNotAdmittedError("busy"))
        sent, mail_send, alert = self.channels()
        with mock.patch.object(self.watcher, "send_alarm_mail", side_effect=mail_send), \
                mock.patch.object(self.watcher, "operator_wake_alert", side_effect=alert), \
                contextlib.redirect_stderr(io.StringIO()):
            for step in range(4):
                self.watcher.scan_seats({"seats": {SEAT: dict(DELIVERY_RECORD)}}, transport,
                                        NOW + 60 * step)
                self.watcher.clear_failure(SEAT)  # each refusal backs the seat off; reset it
        self.assertEqual(sent["mail"], [(SEAT, mid)],
                         "repeated prompt-admission refusals alarm through the streak arm")
        self.assertEqual(len(sent["alert"]), 1)
        receipt = self.read(mid)
        self.assertEqual(receipt.get("wake_first_offer_at"), NOW,
                         "the refusal path records the first offer once and never resets it")
        self.assertEqual(receipt[self.alarm_field()], NOW + 180,
                         "the alarm fires when the streak reaches the bound while the seat reads idle")

    def test_f4_alarm_and_delivery_in_one_scan_still_notes_the_delivery(self):
        mid = "<rev-same@node.helm>"
        self.stalled(mid, "busy", streak=3, age=45)
        sent, mail_send, alert = self.channels()
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "send_alarm_mail", side_effect=mail_send), \
                mock.patch.object(self.watcher, "operator_wake_alert", side_effect=alert), \
                contextlib.redirect_stderr(io.StringIO()):
            self.watcher.scan_seats({"seats": {SEAT: dict(DELIVERY_RECORD)}}, transport, NOW)
        receipt = self.read(mid)
        self.assertEqual(receipt[self.alarm_field()], NOW, "the stall alarm fired in this scan")
        self.assertEqual(receipt["wake_state"], "injected",
                         "and the wake delivered in the same scan")
        self.assertEqual(receipt.get(self.delivered_field()), NOW,
                         "a delivery in the same scan as the alarm is still noted exactly once")

    def test_f5_stall_alarm_budget_is_per_scan_not_per_seat(self):
        per_scan = self.consumer(self.watcher, "WAKE_ALARMS_PER_SCAN", "the watcher")
        seats = {}
        for index in range(per_scan + 2):
            seat = f"builder{index}"
            record = dict(DELIVERY_RECORD, mailbox=f"consorts/{seat}", hermes_target=seat)
            mailbox = self.home / "Mail" / "consorts" / seat
            for sub in ("new", "cur", "tmp"):
                (mailbox / sub).mkdir(parents=True, exist_ok=True)
            mid = f"<rev-fleet{index}@node.helm>"
            (mailbox / "new" / f"1_fleet{index}.kikin-kushi").write_text(mail_file(mid),
                                                                         encoding="utf-8")
            self.mailcortex.write_wake_receipt(
                seat, mid, "queued", reason="busy", wake_attempts=3,
                wake_first_offer_at=NOW - 45, wake_refusal_streak=3,
                wake_last_refusal_reason="busy", wake_refusal_reasons=["busy"],
                wake_updated_at=NOW - 30)
            seats[seat] = record
        sent, mail_send, alert = self.channels()
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "send_alarm_mail", side_effect=mail_send), \
                mock.patch.object(self.watcher, "operator_wake_alert", side_effect=alert), \
                contextlib.redirect_stderr(io.StringIO()):
            self.watcher.scan_once({"seats": seats}, transport, NOW)
        self.assertEqual(len(sent["mail"]), per_scan,
                         "one watcher pass over many seats raises at most "
                         "WAKE_ALARMS_PER_SCAN stall alarms in total, not one budget per seat")

    def alarm_notice_mail(self, mid: str) -> Path:
        path = self.mailbox / "new" / f"1_notice_{mid.strip('<>').split('@')[0]}.kikin-kushi"
        path.write_text(
            "From: mailcortex@kikin.helm\nTo: builder@kikin.helm\n"
            "Subject: [mailcortex-alarm] seat builder: wake undelivered for 9 min\n"
            f"Message-ID: {mid}\nDate: Mon, 30 Nov 2026 03:00:00 +1100\n\nbody\n",
            encoding="utf-8")
        return path

    def test_alarm_notice_is_never_alarmed_on_the_normal_path(self):
        """Re-review High: the subject guard must run BEFORE maybe_raise_wake_alarm.

        An alarm notice carrying a stale receipt must be filed as observed and
        never raise another alarm about itself.
        """
        mid = "<rev-notice@node.helm>"
        self.alarm_notice_mail(mid)
        self.receipt(mid, wake_state="queued", reason="busy", wake_attempts=3,
                   wake_first_offer_at=NOW - 45, wake_refusal_streak=3,
                   wake_last_refusal_reason="busy", wake_refusal_reasons=["busy"],
                   wake_updated_at=NOW - 30)
        sent, mail_send, alert = self.channels()
        transport = FakeTransport()
        with mock.patch.object(self.watcher, "send_alarm_mail", side_effect=mail_send), \
                mock.patch.object(self.watcher, "operator_wake_alert", side_effect=alert), \
                contextlib.redirect_stderr(io.StringIO()):
            self.watcher.scan_seats({"seats": {SEAT: dict(DELIVERY_RECORD)}}, transport, NOW)
        self.assertEqual(sent, {"mail": [], "alert": []},
                         "an alarm notice never raises a stall alarm about itself")
        self.assertEqual(transport.prompts, [], "and is never woken")
        receipt = self.read(mid)
        self.assertEqual(receipt.get("reason"), "alarm_notice")
        self.assertEqual(receipt.get("wake_state"), "observed")

    def test_alarm_notice_is_never_stored_on_the_native_path(self):
        """Re-review High: the agent-peer-native store must also sit behind the subject guard."""
        mid = "<rev-notice-native@node.helm>"
        self.alarm_notice_mail(mid)

        class FakeNativePeer:
            class CoordinatorUnavailable(Exception):
                pass

        class FakeNativeAdapter:
            peer = FakeNativePeer

            def __init__(self):
                self.stored = []

            def store(self, record, path):
                self.stored.append(path.name)
                return {"state": "accepted", "message_id": "peer-1"}

        record = dict(DELIVERY_RECORD, transport="agent-peer-native",
                      native_endpoint="http://unreachable.invalid")
        adapter = FakeNativeAdapter()
        with contextlib.redirect_stderr(io.StringIO()):
            self.watcher.scan_seats({"seats": {SEAT: record}}, adapter, NOW)
        self.assertEqual(adapter.stored, [],
                         "an alarm notice is never stored into the native peer's wake queue")
        receipt = self.read(mid)
        self.assertEqual(receipt.get("reason"), "alarm_notice")
        self.assertEqual(receipt.get("wake_state"), "observed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
