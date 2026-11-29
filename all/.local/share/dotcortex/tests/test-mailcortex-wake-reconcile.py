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
        """One watcher cycle over this seat, through the scan the daemon runs."""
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
