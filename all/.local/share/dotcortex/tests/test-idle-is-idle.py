#!/usr/bin/env python3
#!/usr/bin/env python3
"""RED tests for the 2026-12-11 "idle is idle" ruling (claude-warm seat supervisor).

Contract:
A. The compaction gate decides idle from transcript and lifecycle state, never
   from the screen classification.  A draft, a Tip line, an update banner or an
   unrecognised screen never refuse compaction; a readable draft is captured
   before the relaunch and typed back unsubmitted into the new session.
B. The Desk never depends on the screen: the approval gate files a held request
   on the Desk at ask time, and the supervisor's hold timeout declines that
   Desk item on time even when the dialog is not recognised (gate record plus
   the transcript's pending tool_use), logging dialog_unknown rate-limited.
C. Transcript uncertainty, a session/pid change, PTY ownership and a genuinely
   open turn or tool still refuse compaction exactly as before.
D. The input-box scan stops at the box's real borders (corner glyphs included),
   so a Tip line or banner under the prompt is not input.
"""
import base64
import contextlib
import gzip
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parents[5]
HERE = REPO / "all/.local/share/dotcortex/tests"
BIN = REPO / "all/.local/bin"
LIB = REPO / "all/.local/lib/dotcortex"
STUCK_B64 = HERE / "fixtures/hb-auryn-stuck-screen-20261211.ansi.b64"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


def stuck_screen():
    return gzip.decompress(base64.b64decode(STUCK_B64.read_text()))


def feed_screen(classifier, text):
    classifier.feed(("\x1b[2J\x1b[H" + text).encode())


class IdleIsIdleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="idle-is-idle.")
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name)
        self.warm = load("warm_idle_is_idle", BIN / "claude-warm")
        self.hold = load("approval_hold_pty", LIB / "approval_hold_pty.py")
        self.settings = load("compaction_settings", LIB / "compaction_settings.py")
        self.runtime = load("claude_approval_runtime", LIB / "claude_approval_runtime.py")

    # ------------------------------------------------------------- D: reader
    def test_input_box_scan_stops_at_cornered_border(self):
        classifier = self.warm.ClaudeScreenClassifier()
        feed_screen(classifier, "❯\r\n╰──────────╯\r\nTip: use /btw for side questions\r\n✻ Update installed · restart to apply\r\n")
        self.assertTrue(classifier.screen.complete())
        self.assertEqual(classifier.prompt_input_state(), "empty")

    def test_input_box_scan_still_stops_at_plain_border(self):
        classifier = self.warm.ClaudeScreenClassifier()
        feed_screen(classifier, "❯\r\n──────────\r\nTip: use /btw for side questions\r\n")
        self.assertEqual(classifier.prompt_input_state(), "empty")

    def test_draft_is_read_for_preservation(self):
        classifier = self.warm.ClaudeScreenClassifier()
        feed_screen(classifier, "❯ fix the parser\r\n╰──────────╯\r\nTip: use /btw\r\n")
        self.assertEqual(classifier.prompt_input_state(), "typed")
        self.assertEqual(classifier.prompt_draft_text(), "fix the parser")

    # ------------------------------------------------- A: gate never reads screen
    def quiet_owner(self, screen_text, **over):
        classifier = self.warm.ClaudeScreenClassifier()
        feed_screen(classifier, screen_text)
        owner = types.SimpleNamespace(
            status="idle", turn_open=False, activity_only_active=False,
            transcript_gate_active=lambda: False, transcript_partial=b"",
            mailcortex_input_dirty=False, screen_classifier=classifier,
            _pty_still_owned=lambda: True, selector=None,
            session_id="fixture-session", pid=4321, timer_generation=7,
            _idle_anchor=lambda: 123.0,
            _guard_log=mock.Mock(),
        )
        for key, value in over.items():
            setattr(owner, key, value)
        return owner

    def test_tip_and_banner_under_prompt_never_veto_compaction(self):
        owner = self.quiet_owner("❯\r\n╰──────────╯\r\nTip: use /btw for side questions\r\n✻ Update installed · restart to apply\r\n")
        self.assertTrue(self.settings.owner_input_quiet(owner))
        conditions = [call.kwargs.get("condition") for call in owner._guard_log.call_args_list
                      if call.args and call.args[0] == "owner-input-not-quiet"]
        self.assertNotIn("draft", conditions)

    def test_draft_present_does_not_veto_compaction_or_adoption(self):
        owner = self.quiet_owner("❯ fix the parser\r\n╰──────────╯\r\nTip: x\r\n")
        self.assertTrue(self.settings.owner_input_quiet(owner))
        source = self.base / "transcript.jsonl"
        source.write_bytes(b'{"type":"user","message":{"content":[]}}\n')
        digest = hashlib.sha256(source.read_bytes()).digest()
        epoch = ("fixture-session", 4321, 7, 123.0)
        self.assertEqual(self.settings.source_still_current_reason(owner, source, digest, epoch), "current")
        self.assertTrue(self.settings.source_adoption_permitted(owner, epoch))

    def test_draft_captured_before_relaunch_and_restored_unsubmitted(self):
        classifier = self.warm.ClaudeScreenClassifier()
        feed_screen(classifier, "❯ fix the parser\r\n╰──────────╯\r\n")
        owner = types.SimpleNamespace(screen_classifier=classifier, offline_draft=None, _guard_log=mock.Mock())
        self.warm.Supervisor._capture_offline_draft.__get__(owner)()
        self.assertEqual(owner.offline_draft, "fix the parser")
        read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.addCleanup(lambda: os.close(read_fd))
        self.addCleanup(lambda: os.close(write_fd))
        empty = self.warm.ClaudeScreenClassifier()
        feed_screen(empty, "❯\r\n╰──────────╯\r\n")
        restorer = types.SimpleNamespace(
            master_fd=write_fd, mailcortex_admission_lock=threading.RLock(),
            screen_classifier=empty, screen_state="idle",
            pending_draft_restore=owner.offline_draft, mailcortex_input_dirty=False,
            _guard_log=mock.Mock(),
        )
        self.warm.Supervisor._maybe_restore_draft.__get__(restorer)()
        self.assertEqual(os.read(read_fd, 4096), b"fix the parser")
        self.assertIsNone(restorer.pending_draft_restore)

    def test_unreadable_draft_logs_visible_rows_and_compacts_anyway(self):
        classifier = self.warm.ClaudeScreenClassifier()
        classifier.feed(stuck_screen())
        owner = types.SimpleNamespace(screen_classifier=classifier, offline_draft="sentinel", _guard_log=mock.Mock())
        self.warm.Supervisor._capture_offline_draft.__get__(owner)()
        self.assertIsNone(owner.offline_draft)
        events = [call.args[0] for call in owner._guard_log.call_args_list]
        self.assertIn("offline-compact:draft-unreadable", events)

    # ------------------------------------------------------- C: kept safeties
    def test_transcript_uncertain_still_refuses(self):
        owner = self.quiet_owner("❯\r\n╰──────────╯\r\n", transcript_gate_active=lambda: True)
        self.assertFalse(self.settings.owner_input_quiet(owner))
        conditions = [call.kwargs.get("condition") for call in owner._guard_log.call_args_list
                      if call.args and call.args[0] == "owner-input-not-quiet"]
        self.assertIn("transcript-uncertain-or-partial", conditions)

    def test_open_turn_and_open_tool_still_refuse(self):
        owner = self.quiet_owner("❯\r\n╰──────────╯\r\n", status="active", turn_open=True)
        self.assertFalse(self.settings.owner_input_quiet(owner))
        self.assertEqual(self.warm.compaction_busy(owner), "turn-open")
        transcript = self.base / "open-tool.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant",
            "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                  "input": {"command": "rm -rf /fixture"}}]},
        }) + "\n")
        owner2 = self.quiet_owner("❯\r\n╰──────────╯\r\n", transcript_path=transcript)
        self.assertEqual(self.warm.compaction_busy(owner2), "tool-use-open")

    def test_session_pid_and_source_change_still_veto_adoption(self):
        owner = self.quiet_owner("❯\r\n╰──────────╯\r\n")
        source = self.base / "t.jsonl"
        source.write_bytes(b"one\n")
        digest = hashlib.sha256(source.read_bytes()).digest()
        self.assertEqual(self.settings.source_still_current_reason(
            owner, source, digest, ("other-session", 4321, 7, 123.0)), "session-changed")
        self.assertEqual(self.settings.source_still_current_reason(
            owner, source, digest, ("fixture-session", 9999, 7, 123.0)), "pid-changed")
        other = hashlib.sha256(b"two\n").digest()
        self.assertEqual(self.settings.source_still_current_reason(
            owner, source, other, ("fixture-session", 4321, 7, 123.0)), "source-changed")

    def test_pty_not_owned_still_refuses(self):
        owner = self.quiet_owner("❯\r\n╰──────────╯\r\n", _pty_still_owned=lambda: False)
        self.assertFalse(self.settings.owner_input_quiet(owner))
        conditions = [call.kwargs.get("condition") for call in owner._guard_log.call_args_list
                      if call.args and call.args[0] == "owner-input-not-quiet"]
        self.assertIn("pty-not-owned", conditions)

    # ------------------------------------------- B: Desk never depends on screen
    def gate_env(self):
        manifest = self.base / "manifest.json"
        manifest.write_text(json.dumps({
            "coordinator_ops": {"seat_account": "YOUR_SEAT@YOUR_HOST.helm"},
            "unattended": {"hold_timeout_minutes": 10},
        }))
        self.queue = self.base / "queue.jsonl"
        self.gate_log = self.base / "kikin.jsonl"
        return {
            "HOME": str(self.base),
            "SO_APPROVAL_KIKIN_MANIFEST": str(manifest),
            "SO_APPROVAL_MORNING_QUEUE": str(self.queue),
            "SO_APPROVAL_KIKIN_LOG": str(self.gate_log),
            "TELEGRAM_STATE_DIR": "",
            "APPROVAL_TELEGRAM_BOT_TOKEN": "",
        }

    def file_ask_on_desk(self, env, session="fixture-session", reason="compound_refused:segment_0:rm:TimeoutError",
                         card_request=None):
        """File a held Desk item through the real runtime, then log the ask."""
        manifest = json.loads(pathlib.Path(env["SO_APPROVAL_KIKIN_MANIFEST"]).read_text())
        event = {"hook_event_name": "PermissionRequest", "tool_name": "Bash",
                 "tool_input": {"command": "rm -rf /fixture"}, "cwd": str(self.base),
                 "session_id": session}
        with mock.patch.dict(os.environ, env):
            item_id = self.runtime._queue_upsert(event, reason, "presence", manifest, status="held")
            nonce = self.runtime._queue_begin_hold(item_id, manifest)
            self.assertIsNotNone(nonce)
            if card_request is not None:
                self.runtime._queue_update(item_id, lambda item: item.update(card_request=card_request))
            with self.gate_log.open("a") as log:
                log.write(json.dumps({
                "ts": "2026-12-11T04:14:19Z", "session": session, "tool": "Bash",
                "decision": "ask", "reason": reason, "input_sha": "abcdef123456",
                "queue_id": item_id, "hold_status": "held", "hold_nonce": nonce,
                **({"card_request": card_request} if card_request is not None else {}),
                }) + "\n")
        return item_id, nonce, reason

    def hold_owner(self, screen_bytes, env, **over):
        read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        self.addCleanup(lambda: os.close(read_fd))
        self.addCleanup(lambda: os.close(write_fd))
        classifier = self.warm.ClaudeScreenClassifier()
        classifier.feed(screen_bytes)
        owner = types.SimpleNamespace(
            session_id="fixture-session",
            screen_classifier=classifier, screen_state=None,
            hold_timer=None, mailcortex_input_dirty=False,
            master_fd=write_fd, mailcortex_admission_lock=threading.RLock(),
            status="active", compacting=False, recovery_pending=False, recovery_awaiting=False,
            _mailcortex_barrier=contextlib.nullcontext,
            _mailcortex_refresh_screen=lambda: False,
            _hold_input_pending=lambda: False,
            transcript_path=None,
            _guard_log=mock.Mock(), _hold_denied=mock.Mock(), _mark_turn_ended=mock.Mock(),
        )
        for name in ("_hold_screen", "_hold_maybe_record", "_hold_expire", "_hold_denied",
                     "_hold_open_gate_record", "_hold_gate_records", "_hold_gate_item",
                     "_hold_gate_live_peek", "_hold_log_unknown",
                     "_decline_open_hold_now", "_capture_offline_draft", "_maybe_restore_draft"):
            fn = getattr(self.warm.Supervisor, name, None)
            if fn is not None:
                setattr(owner, name, fn.__get__(owner))
        for key, value in over.items():
            setattr(owner, key, value)
        return owner, read_fd, write_fd

    def test_stuck_dialog_screen_still_times_out_to_the_desk(self):
        env = self.gate_env()
        item_id, nonce, reason = self.file_ask_on_desk(env)
        owner, read_fd, write_fd = self.hold_owner(stuck_screen(), env)
        # The captured 2026-12-11 screen defeats the screen reader entirely.
        self.assertFalse(owner.screen_classifier.screen.complete())
        self.assertIsNone(owner._hold_screen())
        with mock.patch.dict(os.environ, env):
            owner._hold_maybe_record("unknown")
            self.assertIsNotNone(owner.hold_timer)
            identity = owner.hold_timer.identity()
            self.assertEqual(identity, "gate:" + item_id)
            owner.hold_timer._first_seen = 0.0
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")  # one deny key, on the real PTY fd
            owner._mark_turn_ended.assert_called_once_with("hold-denied")
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "open")
            self.assertEqual(item["away_reason"], "hold_timeout")
            ledger = self.base / ".local/state/dotcortex/pty-hold-ledger.jsonl"
            lines = ledger.read_text().splitlines()
            denied = [json.loads(line) for line in lines if json.loads(line)["action"] == "hold_timeout_denied"]
            self.assertEqual(len(denied), 1)
            self.assertEqual(denied[0]["queue_id"], item_id)
            unknown = [json.loads(line) for line in lines if json.loads(line)["action"] == "dialog_unknown"]
            self.assertEqual(len(unknown), 1)  # logged, rate-limited, but never blocking

    def test_open_permission_prompt_is_declined_to_desk_before_compaction(self):
        env = self.gate_env()
        item_id, nonce, reason = self.file_ask_on_desk(env)
        transcript = self.base / "open-tool.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant",
            "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                  "input": {"command": "rm -rf /fixture"}}]},
        }) + "\n")
        owner, read_fd, write_fd = self.hold_owner(stuck_screen(), env, transcript_path=transcript)
        with mock.patch.dict(os.environ, env):
            owner._decline_open_hold_now()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")  # one deny key, on the real PTY fd
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "open")
            self.assertEqual(item["away_reason"], "hold_timeout")
            owner._mark_turn_ended.assert_called_once_with("hold-denied")
            ledger = self.base / ".local/state/dotcortex/pty-hold-ledger.jsonl"
            actions = [json.loads(line)["action"] for line in ledger.read_text().splitlines()]
            self.assertIn("hold_timeout_denied", actions)

    # ------------------- review of dd3c6dcc8 (Codex verdict: CHANGES REQUESTED)
    RECOGNISED_PROMPT = (
        "Bash command: rm -rf /fixture\r\n"
        "Do you want to proceed?\r\n"
        "\u276f 1. Yes\r\n"
        "  2. No\r\n"
        "Esc to cancel\r\n"
    )

    CARD_KEY = "1a" * 32

    @contextlib.contextmanager
    def card_fixture(self, capability="valid", screen=None):
        env = self.gate_env()
        state = self.base / ".claude/channels/telegram-fixture"
        self.card_dir = state / "gate"
        self.card_dir.mkdir(parents=True, mode=0o700)
        env["TELEGRAM_STATE_DIR"] = str(state)
        self.card_clock = time.time()
        self.card_key = self.CARD_KEY
        self.card_at = self.card_clock
        if capability != "absent":
            self.card_file("card-capability.json", {
                "schema": 1, "kind": "capability", "card_markers": True,
                "pid": os.getpid() if capability != "dead" else 2147483647, "ts": self.card_at,
            }, capability)
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(self.warm, "_hold_now", side_effect=lambda: self.card_clock), \
                mock.patch.object(time, "time", side_effect=lambda: self.card_clock):
            item, nonce, _ = self.file_ask_on_desk(env, card_request={
                "key": self.card_key, "requested_at": self.card_at})
            owner, read_fd, _ = self.hold_owner(self.RECOGNISED_PROMPT.encode(), env,
                                                _hold_denied=mock.Mock())
            if screen is not None:
                owner._hold_screen = screen
            else:
                self.assertIsNotNone(owner._hold_screen())
            owner._hold_maybe_record("blocked")
            yield env, item, nonce, owner, read_fd

    def card_file(self, name, record, mode="valid"):
        path = self.card_dir / name
        target = path.with_suffix(".target") if mode == "symlink" else path
        target.write_text(json.dumps(record))
        target.chmod(0o660 if mode == "writable" else 0o600)
        if mode == "symlink":
            path.symlink_to(target)

    def put_card(self, ts, mode="valid", key=None):
        self.card_file(self.card_key[:32] + ".card.json", {
            "schema": 1, "kind": "card", "key": key or self.card_key, "ts": ts,
        }, mode)

    def assert_no_deny(self, read_fd):
        with self.assertRaises(BlockingIOError):
            os.read(read_fd, 16)

    def test_missing_card_declines_once_and_keeps_the_desk_item(self):
        with self.card_fixture() as (_, item, _, owner, read_fd):
            self.card_clock += 19
            owner._hold_expire()
            self.assert_no_deny(read_fd)
            self.card_clock += 1
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")
            row = self.runtime._queue_peek_item(item)
            self.assertEqual(row["status"], "open")
            self.assertEqual(row["away_reason"], "hold_timeout")
            owner._hold_denied.assert_called_once_with(item, no_card=True)
            owner._hold_expire()
            self.assert_no_deny(read_fd)

    def test_timely_card_keeps_the_original_hold(self):
        with self.card_fixture() as (_, item, _, owner, read_fd):
            self.put_card(self.card_at + 2)
            self.card_clock += 20
            owner._hold_expire()
            self.assert_no_deny(read_fd)
            self.card_clock += 580
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")
            owner._hold_denied.assert_called_once_with(item)

    def test_missing_or_invalid_capability_keeps_the_original_hold(self):
        for cap in ("absent", "dead", "symlink", "writable"):
            with self.subTest(cap=cap), self.card_fixture(cap) as (_, _, _, owner, read_fd):
                self.card_clock += 20
                owner._hold_expire()
                self.assert_no_deny(read_fd)
                self.card_clock += 580
                owner._hold_expire()
                self.assertEqual(os.read(read_fd, 16), b"\x1b")
            shutil.rmtree(self.card_dir.parent)
            self.gate_log.unlink()
            self.queue.unlink()

    def test_late_stale_wrong_key_and_insecure_markers_do_not_hold(self):
        for offset, mode, key in ((21, "valid", None), (-11, "valid", None),
                                  (2, "symlink", None), (2, "writable", None),
                                  (2, "valid", self.CARD_KEY[:32] + "ab" * 16)):
            with self.subTest(offset=offset, mode=mode, key=key), \
                    self.card_fixture() as (_, _, _, owner, read_fd):
                self.put_card(self.card_at + offset, mode, key)
                self.card_clock += 21
                owner._hold_expire()
                self.assertEqual(os.read(read_fd, 16), b"\x1b")
            shutil.rmtree(self.card_dir.parent)
            self.gate_log.unlink()
            self.queue.unlink()

    def test_two_identical_requests_cannot_share_a_card(self):
        with self.card_fixture() as (env, item, nonce, owner, read_fd):
            self.card_clock += 2
            self.put_card(self.card_clock)
            owner._hold_expire()
            self.assert_no_deny(read_fd)
            self.assertTrue(self.runtime._finish_hold(item, nonce, "timeout"))
            self.card_clock += 1
            second, second_nonce, _ = self.file_ask_on_desk(env, card_request={
                "key": self.card_key, "requested_at": self.card_clock})
            self.assertEqual(second, item)
            self.assertNotEqual(second_nonce, nonce)
            owner._hold_maybe_record("blocked")
            self.card_clock += 20
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")

    def test_two_identical_requests_with_distinct_cards_can_both_wait(self):
        with self.card_fixture() as (env, item, nonce, owner, read_fd):
            self.card_clock += 2
            self.put_card(self.card_clock)
            owner._hold_expire()
            self.assertTrue(self.runtime._finish_hold(item, nonce, "timeout"))
            self.card_clock += 1
            self.file_ask_on_desk(env, card_request={
                "key": self.card_key, "requested_at": self.card_clock})
            owner._hold_maybe_record("blocked")
            self.card_clock += 2
            self.put_card(self.card_clock)
            self.card_clock += 18
            owner._hold_expire()
            self.assert_no_deny(read_fd)
            self.card_clock += 580
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")

    def test_no_card_does_not_deny_unidentified_changed_or_answered_screen(self):
        screen = [self.RECOGNISED_PROMPT]
        with self.card_fixture(screen=lambda: screen[0]) as (_, item, _, owner, read_fd):
            self.card_clock += 20
            for visible in (None, self.RECOGNISED_PROMPT.replace("/fixture", "/another"), self.RECOGNISED_PROMPT):
                screen[0] = visible
                owner._hold_input_pending = lambda: visible == self.RECOGNISED_PROMPT
                owner._hold_expire()
                self.assert_no_deny(read_fd)
                self.assertEqual(self.runtime._queue_peek_item(item)["status"], "held")
            # The operator's terminal input clears the armed timer.
            owner.hold_timer.clear()
            owner.mailcortex_input_dirty = True
            owner.last_hold_local_input = self.card_clock
            screen[0] = None
            owner._hold_maybe_record("idle")
            owner.mailcortex_input_dirty = False
            screen[0] = self.RECOGNISED_PROMPT
            owner._hold_maybe_record("blocked")
            owner._hold_expire()
            self.assert_no_deny(read_fd)

    def test_no_card_and_unrecognised_screen_releases_the_desk_at_legacy_deadline(self):
        with self.card_fixture(screen=lambda: None) as (_, item, _, owner, read_fd):
            self.card_clock += 20
            owner._hold_expire()
            self.assert_no_deny(read_fd)
            self.assertEqual(self.runtime._queue_peek_item(item)["status"], "held")
            self.card_clock += 580
            owner._hold_expire()
            self.assert_no_deny(read_fd)
            self.assertEqual(self.runtime._queue_peek_item(item)["status"], "open")
            owner._hold_denied.assert_not_called()

    def test_confirmation_window_is_bounded(self):
        name = "card_confirmation_seconds"
        for raw, expected in ((None, 20), (False, 20), (float("inf"), 20), (0, 1), (12, 12), (360, 60)):
            with self.subTest(raw=raw):
                self.assertEqual(self.hold.card_confirmation_seconds({name: raw}), expected)

    def test_card_expiry_matches_the_command_box_immediately_above_the_question(self):
        box = ("Bash command · From the general-purpose agent\n"
               "Run the fixture command\n"
               "────────────────\n"
               "│ rm -rf /fixture\n"
               "────────────────\n")
        question = "Do you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel\n"
        request = {"tool_name": "Bash", "tool_input": {"command": "rm -rf /fixture"}}
        matches = self.hold.screen_matches_request
        profile = self.hold.CLAUDE_CODE_PROFILE
        self.assertTrue(matches(box + question, profile, request))
        self.assertFalse(matches(box + "MCP tool (unrelated)\n" + question, profile, request))
        self.assertFalse(matches(box + question + "Write file\n" + question, profile, request))

    def test_recognised_desk_held_prompt_uses_the_gate_record_not_the_screen_timer(self):
        env = self.gate_env()
        item_id, nonce, reason = self.file_ask_on_desk(env)
        owner, read_fd, write_fd = self.hold_owner(b"", env, _hold_screen=lambda: self.RECOGNISED_PROMPT)
        with mock.patch.dict(os.environ, env):
            owner._hold_maybe_record("blocked")
            self.assertIsNotNone(owner.hold_timer)
            # A recognised prompt with a live Desk record must arm the GATE
            # identity, so the timeout finishes the Desk item itself instead
            # of falling back to the legacy screen timer.
            self.assertEqual(owner.hold_timer.identity(), "gate:" + item_id)
            owner.hold_timer._first_seen = 0.0
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            self.assertEqual(len(records), 1)  # no legacy fallback queue item
            item = records[0]
            self.assertEqual(item["id"], item_id)
            self.assertEqual(item["status"], "open")
            self.assertEqual(item["away_reason"], "hold_timeout")
            self.assertNotIn("hold_nonce", item)

    def test_operator_answer_between_the_gate_check_and_the_write_blocks_the_deny(self):
        env = self.gate_env()
        item_id, nonce, reason = self.file_ask_on_desk(env)
        manifest = json.loads(pathlib.Path(env["SO_APPROVAL_KIKIN_MANIFEST"]).read_text())
        manifest["unattended"]["admiral_telegram_user_id"] = "424242"
        manifest["unattended"]["presence_file"] = str(self.base / "last-seen")
        owner, read_fd, write_fd = self.hold_owner(stuck_screen(), env)
        with mock.patch.dict(os.environ, env):
            owner._hold_maybe_record("unknown")
            self.assertEqual(owner.hold_timer.identity(), "gate:" + item_id)
            # Deterministic interleaving: the operator answers through the
            # Desk after the deny path's first gate check but before the
            # single ESC write (injected at the screen read in between).
            real_screen = owner._hold_screen
            def racing_screen():
                self.assertTrue(self.runtime._queue_answer(item_id, nonce, "allow", "424242", manifest))
                return real_screen()
            owner._hold_screen = racing_screen
            owner.hold_timer._first_seen = 0.0
            owner._hold_expire()
            with self.assertRaises(BlockingIOError):
                os.read(read_fd, 16)  # no deny key was written
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "held")
            self.assertEqual(item.get("hold_answer"), "allow")
            # A stale timeout must never clobber the operator's answer.
            self.assertFalse(self.runtime._finish_hold(item_id, nonce, "timeout"))
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "held")
            self.assertEqual(item.get("hold_answer"), "allow")

    def test_automatic_compaction_refuses_on_a_genuinely_open_turn_or_tool(self):
        transcript = self.base / "open-tool.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant",
            "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                  "input": {"command": "rm -rf /fixture"}}]},
        }) + "\n")
        common = dict(
            offline_compact_stage=None, enabled=True, dirty=True, pid=os.getpid(), compacting=False,
            transcript_quiescence_deadline=None, current_tokens=10**9, offline_compact_ceiling=10**9,
            _guard_offline=mock.Mock(), _offline_compact_trigger=lambda manual=False: (False, "cache-warm"),
             _offline_idle_age=lambda: 0, usage_limit_until=0, cache_idle_seconds=None,
        )
        owner = self.quiet_owner("\u276f\r\n\u2570\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256f\r\n", turn_open=True, **common)
        self.assertEqual(self.warm.Supervisor._offline_compact_pass.__get__(owner)(manual=False),
                         ("refused", "turn-open"))
        owner2 = self.quiet_owner("\u276f\r\n\u2570\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256f\r\n", transcript_path=transcript, **common)
        self.assertEqual(self.warm.Supervisor._offline_compact_pass.__get__(owner2)(manual=False),
                         ("refused", "tool-use-open"))

    def test_held_desk_item_without_nonce_is_filed_open_not_stranded(self):
        env = self.gate_env()
        manifest = json.loads(pathlib.Path(env["SO_APPROVAL_KIKIN_MANIFEST"]).read_text())
        event = {"hook_event_name": "PermissionRequest", "tool_name": "Bash",
                 "tool_input": {"command": "rm -rf /fixture"}, "cwd": str(self.base),
                 "session_id": "fixture-session"}
        with mock.patch.dict(os.environ, env):
            item_id = self.runtime._queue_upsert(event, "compound_refused:seg:rm:TimeoutError", "presence",
                                                 manifest, status="held")
            # hold acquisition failed: the item is 'held' but has no nonce/deadline
            self.gate_log.write_text(json.dumps({
                "ts": "2026-12-11T04:14:19Z", "session": "fixture-session", "tool": "Bash",
                "decision": "ask", "reason": "compound_refused:seg:rm:TimeoutError",
                "input_sha": "abcdef123456", "queue_id": item_id, "hold_status": "held",
            }) + "\n")
        owner, read_fd, write_fd = self.hold_owner(stuck_screen(), env)
        with mock.patch.dict(os.environ, env):
            owner._hold_maybe_record("unknown")
            self.assertEqual(owner.hold_timer.identity(), "gate:" + item_id)
            owner.hold_timer._first_seen = 0.0
            owner._hold_expire()
            self.assertEqual(os.read(read_fd, 16), b"\x1b")
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "open")  # released, never stranded 'held'

    def test_answer_cannot_land_inside_the_deny_critical_section(self):
        # review of 93f07a64a: the final gate check and the ESC write must be
        # atomic against an operator answer -- both take the queue file lock,
        # so the answer lands either before the check (deny aborts) or after
        # the write (item already finished) -- never in between.  The
        # interleaving is injected deterministically: the answer is attempted
        # while the deny holds the lock.
        env = self.gate_env()
        item_id, nonce, reason = self.file_ask_on_desk(env)
        manifest = json.loads(pathlib.Path(env["SO_APPROVAL_KIKIN_MANIFEST"]).read_text())
        manifest["unattended"]["admiral_telegram_user_id"] = "424242"
        manifest["unattended"]["presence_file"] = str(self.base / "last-seen")
        owner, read_fd, write_fd = self.hold_owner(stuck_screen(), env)
        with mock.patch.dict(os.environ, env):
            owner._hold_maybe_record("unknown")
            timer = owner.hold_timer
            timer._first_seen = 0.0
            profile = self.warm._hold_profile()
            gate = owner._hold_open_gate_record()
            self.assertIsNotNone(gate)
            attempts = []
            def gate_live():
                try:
                    with mock.patch.dict(os.environ, env):
                        attempts.append(self.runtime._queue_answer(
                            item_id, nonce, "allow", "424242", manifest))
                except OSError:
                    attempts.append("blocked")
                return gate
            queue_write = mock.Mock()
            result = self.hold.deny_expired_gate_prompt(
                owner, timer, profile,
                gate_check=lambda: gate,
                read_screen=owner._hold_screen,
                now=self.warm._hold_now,
                queue_write=queue_write,
                queue_lock=lambda: self.runtime._morning_queue_file(),
                gate_live=gate_live,
            )
            self.assertTrue(result)
            self.assertEqual(attempts, ["blocked"])  # the lock refused the answer in-window
            self.assertEqual(os.read(read_fd, 16), b"\x1b")
            queue_write.assert_called_once()
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "held")
            self.assertNotIn("hold_answer", item)  # no answer landed inside the window

    def test_held_item_without_deadline_is_swept_open_not_infinite(self):
        # review of 93f07a64a: the sweeper must not treat a missing hold
        # deadline as infinity -- a nonce-less held item is retired, not
        # stranded forever.
        env = self.gate_env()
        manifest = json.loads(pathlib.Path(env["SO_APPROVAL_KIKIN_MANIFEST"]).read_text())
        event = {"hook_event_name": "PermissionRequest", "tool_name": "Bash",
                 "tool_input": {"command": "rm -rf /fixture"}, "cwd": str(self.base),
                 "session_id": "fixture-session"}
        with mock.patch.dict(os.environ, env):
            item_id = self.runtime._queue_upsert(event, "compound_refused:x", "presence",
                                                 manifest, status="held")
            self.runtime._queue_sweep()
            with self.queue.open() as handle:
                records = self.runtime._queue_read(handle)
            item = next(row for row in records if row["id"] == item_id)
            self.assertEqual(item["status"], "open")
            self.assertEqual(item["away_reason"], "hold_timeout")


if __name__ == "__main__":
    unittest.main(verbosity=2)
