#!/usr/bin/env python3
"""Claude's usage-limit menu: option 1, at any width, also while starting."""
import contextlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import textwrap
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[5]
BIN = ROOT / "all/.local/bin"
os.environ.setdefault("CLAUDE_WARM_TEST", "1")
sys.path.insert(0, str(BIN))


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


warm = load("usage_menu_warm", BIN / "claude-warm")
mail = load("usage_menu_mail", BIN / "mailcortex_claude.py")
mail_tests = load("usage_menu_mail_tests", Path(__file__).with_name("test-mailcortex-claude.py"))

ROWS = ("Stop and wait for limit to reset",
        "Wait here, then continue automatically shortly",
        "Add funds to continue with usage credits",
        "Upgrade your plan")
FOOTER = "Enter to confirm \u00b7 Esc to cancel"
UP, ENTER = b"\x1b[A", b"\r"
# tmux passthrough around a graphics query: what Claude sends at start in tmux.
TMUX_QUERY = b"\x1bPtmux;\x1b\x1b_Gi=7,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\x1b\\\x1b\\"
PROMPT = "\u2500" * 40 + "\r\n\u276f \r\n" + "\u2500" * 40 + "\r\n  ? for shortcuts"


def menu(row, width=92, rows=ROWS):
    """The menu as Claude paints it, wrapped at words like a narrow terminal."""
    lines = ["What do you want to do?", ""]
    for number, label in enumerate(rows, 1):
        glyph = "\u276f" if number == row else " "
        lines += textwrap.wrap(f"{number}. {label}", max(4, width - 2),
                               initial_indent=f"{glyph} ", subsequent_indent="     "[:max(2, min(5, width // 4))],
                               break_long_words=True) or [""]
    lines += [""] + textwrap.wrap(FOOTER, width)
    return "\r\n".join(lines)


def classifier(text):
    c = warm.ClaudeScreenClassifier()
    c.feed(b"\x1b[2J\x1b[H" + (text if isinstance(text, bytes) else text.encode()))
    return c


class ScreenStaysReadable(unittest.TestCase):
    """Text that paints nothing must not blind the screen model."""

    def test_terminal_queries_and_styles_do_not_blind_the_model(self):
        for name, data in {
                "tmux passthrough": TMUX_QUERY,
                "graphics query": b"\x1b_Gi=7,a=q;AAAA\x1b\\",
                "device control string": b"\x1bP+q544e\x1b\\",
                "string terminator": b"\x1b\\",
                "dotted underline": b"\x1b[4:4m\x1b[24m",
                "colon colour": b"\x1b[38:2::200:10:10m\x1b[39m",
                }.items():
            with self.subTest(name=name):
                c = classifier(PROMPT.encode() + data)
                self.assertTrue(c.screen.complete())
                self.assertEqual(c.prompt_input_state(), "empty")

    def test_a_query_split_into_single_bytes_leaves_no_text_behind(self):
        c = classifier(PROMPT)
        before = c._visible_text()
        for byte in TMUX_QUERY:
            c.feed(bytes([byte]))
        self.assertTrue(c.screen.complete())
        self.assertEqual(c._visible_text(), before)

    def test_colon_colours_keep_their_meaning_for_ghost_text(self):
        c = classifier("\u276f \x1b[38:2::153:153:153mpublic suggestion\x1b[0m")
        self.assertEqual(c.prompt_input_state(), "empty")
        c = classifier("\u276f \x1b[38:2::200:10:10mtyped words\x1b[0m")
        self.assertEqual(c.prompt_input_state(), "typed")

    def test_erase_characters_blanks_exactly_those_cells(self):
        c = classifier("abcdef\x1b[1;3H\x1b[2X")
        self.assertTrue(c.screen.complete())
        self.assertEqual(c._visible_text(), "ab  ef")

    def test_a_real_mutation_still_blinds_and_is_named_without_its_content(self):
        c = classifier(PROMPT)
        c.feed(b"\x1b[3P")
        self.assertFalse(c.screen.complete())
        self.assertEqual(c.screen.blinded_by, "CSI 3P")
        c.feed(b"\x1b[2J")
        self.assertTrue(c.screen.complete())
        self.assertIsNone(c.screen.blinded_by)


class MenuIsRead(unittest.TestCase):
    def test_the_highlighted_row_is_read_at_every_width(self):
        for width in range(12, 161):
            for row in (1, 2, 3, 4):
                visible = classifier(menu(row, width))._visible_text()
                self.assertEqual(warm.usage_limit_menu_row(visible), row, (width, row))

    def test_enter_belongs_to_option_one_alone(self):
        for width in (20, 43, 92):
            for row in (1, 2, 3, 4):
                dialog = warm.match_known_dialog(classifier(menu(row, width))._visible_text())
                self.assertEqual(dialog.dismiss_key, ENTER if row == 1 else UP, (width, row))

    def test_a_menu_without_the_exact_first_option_is_never_keyed(self):
        for first in ("Stop and wait", "Pause for limit to reset",
                      "Stop and wait for limit to reset and add funds"):
            with self.subTest(first=first):
                text = classifier(menu(1, rows=(first,) + ROWS[1:]))._visible_text()
                self.assertIsNone(warm.match_known_dialog(text))

    def test_two_highlights_or_none_is_never_keyed(self):
        none = menu(1).replace("\u276f", " ")
        two = menu(1).replace("  3. Add", "\u276f 3. Add")
        for text in (none, two):
            self.assertIsNone(warm.match_known_dialog(classifier(text)._visible_text()))

    def test_a_menu_quoted_above_a_live_prompt_is_never_keyed(self):
        text = classifier(menu(1) + "\r\n" + PROMPT)._visible_text()
        self.assertIsNone(warm.match_known_dialog(text))

    def test_no_key_moves_down(self):
        self.assertEqual(set(warm.DIALOG_DISMISS_KEYS), {ENTER, UP})


class Seat:
    """A supervisor's dialog half on a pipe, with Claude's menu behind it."""

    def __init__(self, case, screen, status="idle"):
        self.reader, writer = os.pipe()
        os.set_blocking(writer, False)
        os.set_blocking(self.reader, False)
        case.addCleanup(os.close, self.reader)
        case.addCleanup(os.close, writer)
        home = tempfile.TemporaryDirectory()
        case.addCleanup(home.cleanup)
        self.home = Path(home.name)
        patcher = mock.patch.object(Path, "home", lambda: self.home)
        patcher.start()
        case.addCleanup(patcher.stop)
        self.logged = []
        self.owner = owner = types.SimpleNamespace(
            screen_classifier=classifier(screen), session_id="fixture-session",
            dialog_timer=None, dialog_unknown_logged=False,
            mailcortex_admission_lock=threading.RLock(), master_fd=writer, status=status,
            compacting=False, recovery_pending=False, recovery_awaiting=False,
            mailcortex_input_dirty=False, _mailcortex_barrier=contextlib.nullcontext,
            _mailcortex_refresh_screen=lambda: False, _hold_input_pending=lambda: False,
            _guard_log=lambda event, **fields: self.logged.append((event, fields)))
        for name in ("_dialog_screen", "_dialog_visible", "_dialog_maybe_record",
                     "_dialog_maybe_log_unknown", "_dialog_expire"):
            setattr(owner, name, getattr(warm.Supervisor, name).__get__(owner))
        self.clock = 100.0

    def paint(self, screen):
        self.owner.screen_classifier.feed(b"\x1b[2J\x1b[H" + screen.encode())

    def settle(self, seconds=6.0):
        """One look, the settle time, and the supervisor's answer."""
        with mock.patch.object(warm, "_hold_now", side_effect=lambda: self.clock):
            self.owner._dialog_maybe_record()
            self.clock += seconds
            if self.owner.dialog_timer is not None:
                self.owner._dialog_expire()
        try:
            return os.read(self.reader, 64)
        except BlockingIOError:
            return b""

    def ledger(self):
        path = self.home / ".local/state/dotcortex/pty-hold-ledger.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class MenuIsAnswered(unittest.TestCase):
    def test_a_starting_seat_answers_the_menu(self):
        # 24 December, 04:40: the open menu kept the seat at "starting", and
        # "starting" kept the supervisor from answering the menu.
        seat = Seat(self, menu(1), status="starting")
        self.assertEqual(seat.settle(), ENTER)
        self.assertEqual([r["action"] for r in seat.ledger()], ["dialog_dismissed"])

    def test_every_start_row_ends_at_option_one_and_never_at_money(self):
        for width in (20, 43, 92):
            for start in (1, 2, 3, 4):
                with self.subTest(width=width, start=start):
                    row, picked, seat = start, None, Seat(self, menu(start, width), status="starting")
                    for _step in range(6):
                        key = seat.settle()
                        if key == ENTER:
                            picked = row
                            break
                        self.assertEqual(key, UP)
                        row = row - 1 or 4
                        seat.paint(menu(row, width))
                    self.assertEqual((picked, _step), (1, start - 1))

    def test_an_answer_is_never_repeated_on_an_unchanged_screen(self):
        seat = Seat(self, menu(3))
        self.assertEqual(seat.settle(), UP)
        self.assertEqual(seat.settle(), b"")
        seat.paint(PROMPT)
        self.assertEqual(seat.settle(), b"")
        seat.paint(menu(3))
        self.assertEqual(seat.settle(), UP)

    def test_a_refusal_is_recorded_once_and_the_quiet_menu_is_answered_later(self):
        seat = Seat(self, menu(1))
        seat.owner.compacting = True
        self.assertEqual(seat.settle(), b"")
        self.assertEqual(seat.settle(), b"")
        refused = [fields for event, fields in seat.logged if event == "pty-hold-dialog-refused"]
        self.assertEqual([f["reason"] for f in refused], ["compacting"])
        seat.owner.compacting = False
        self.assertEqual(seat.settle(), ENTER)

    def test_a_key_the_terminal_did_not_take_is_tried_again(self):
        seat = Seat(self, menu(1))
        with mock.patch.object(warm.os, "write", side_effect=BlockingIOError):
            self.assertEqual(seat.settle(), b"")
        self.assertEqual(seat.settle(), ENTER)

    def test_a_typed_draft_still_holds_the_answer_back(self):
        seat = Seat(self, menu(1))
        seat.owner.mailcortex_input_dirty = True
        self.assertEqual(seat.settle(), b"")

    def test_a_reworded_menu_is_recorded_and_never_keyed(self):
        seat = Seat(self, menu(1, rows=("Pause until later",) + ROWS[1:]), status="starting")
        self.assertEqual(seat.settle() + seat.settle(), b"")
        self.assertEqual([r["action"] for r in seat.ledger()], ["dialog_unknown"])

    def test_an_unreadable_menu_is_recorded_with_what_blinded_it(self):
        seat = Seat(self, menu(1).encode() + b"\x1b[3P")
        self.assertEqual(seat.settle() + seat.settle(), b"")
        self.assertEqual([r["action"] for r in seat.ledger()], ["dialog_unreadable"])
        self.assertIn(("pty-hold-dialog-unreadable", {"blinded_by": "CSI 3P"}), seat.logged)

    def test_the_main_loop_looks_again_without_new_output(self):
        source = (BIN / "claude-warm").read_text()
        poll = source.index("self.next_hold_gate_poll = monotonic() + 1.0")
        self.assertIn("self._dialog_maybe_record()", source[poll:poll + 400])


LIMIT = "You've hit your 5-hour limit \u00b7 resets 8am (Australia/Melbourne)"


class WakeAtReset(unittest.TestCase):
    def setUp(self):
        self.now, self.mono = 1000.0, 50.0
        for name, value in (("now", lambda: self.now), ("monotonic", lambda: self.mono)):
            patcher = mock.patch.object(warm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.sent, self.logged, self.answer = [], [], "accepted"
        self.seat = types.SimpleNamespace(
            usage_limit_until=None, usage_limit_turn_pending=False,
            _guard_log=lambda event, **fields: self.logged.append(event),
            _usage_limit_deliver=lambda text: self.sent.append(text) or self.answer)
        with mock.patch.object(warm, "parse_usage_limit_reset", return_value=2000.0):
            warm.Supervisor._hold_for_usage_limit(self.seat, LIMIT, turn=True)

    def tick(self, at):
        self.now, self.mono = at, self.mono + 10
        return warm.usage_limit_resume_tick(self.seat)

    def test_never_before_the_reset_and_exactly_once_after_it(self):
        for at in (1000.0, 1999.0, 2000.0):
            self.tick(at)
        self.assertEqual(self.sent, [])
        for at in (2200.0, 2300.0, 9000.0):
            self.tick(at)
        self.assertEqual(self.sent, [warm.USAGE_LIMIT_RESUME_TEXT])

    def test_a_busy_seat_is_tried_again_and_the_operator_told_once(self):
        self.answer = "busy"
        for at in range(2100, 4000, 100):
            self.tick(float(at))
        self.assertEqual(self.logged.count("usage-limit-resume-failed"), 1)
        self.assertIn("usage-limit-resume-failed", warm.OPERATOR_ALERT_EVENTS)
        self.answer = "accepted"
        self.tick(4100.0)
        sent = len(self.sent)
        self.tick(4200.0)
        self.assertEqual(len(self.sent), sent)

    def test_an_uncertain_delivery_is_never_repeated_and_is_reported(self):
        self.answer = "unknown"
        self.tick(2200.0)
        self.tick(2300.0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("usage-limit-resume-failed", self.logged)

    def test_an_answered_turn_means_the_seat_already_went_on(self):
        warm.usage_limit_answered(self.seat, {"type": "assistant", "isApiErrorMessage": True})
        warm.usage_limit_answered(self.seat, {"type": "assistant", "message": {"model": "<synthetic>"}})
        self.assertTrue(self.seat.usage_limit_resume_pending)
        warm.usage_limit_answered(self.seat, {"type": "assistant", "message": {"model": "claude-opus-5-6"}})
        self.assertIsNone(self.seat.usage_limit_until)
        self.tick(2200.0)
        self.assertEqual(self.sent, [])

    def test_mail_waits_for_the_reset_and_for_the_interrupted_turn(self):
        self.now = 1500.0
        self.assertEqual(warm.usage_limit_mail_refusal(self.seat), "usage-limited")
        self.now = 2001.0
        self.assertEqual(warm.usage_limit_mail_refusal(self.seat), "usage-limit-resume-first")
        self.tick(2200.0)
        self.assertIsNone(warm.usage_limit_mail_refusal(self.seat))

    def test_a_limit_read_just_after_its_reset_is_not_held_for_a_day(self):
        self.now = 90000.0
        with mock.patch.object(warm, "parse_usage_limit_reset", return_value=90000.0 + 86390):
            warm.Supervisor._hold_for_usage_limit(self.seat, LIMIT, turn=True)
        self.assertEqual(self.seat.usage_limit_until, 89990.0)


class StuckSeatReachesHim(unittest.TestCase):
    def test_the_alarm_is_raised_inside_ten_minutes(self):
        self.assertLess(warm.STARTING_STALL_SECONDS, 600)

    def test_a_second_relaunch_is_not_silenced_by_the_first(self):
        # 24 December 00:24:02: "suppressed-repeat", he was never told.
        alert = load("usage_menu_alert", ROOT / "all/.local/lib/dotcortex/operator_alert.py")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "CLAUDE_IDLE_ALERT_LEDGER": f"{tmp}/ledger", "CLAUDE_WARM_TEST": "1"}):
            owner = types.SimpleNamespace(completed_turn_epoch=0, channel="c", session_id="one")
            alert.alert(owner, "seat-stuck-starting", {"waited": 540})
            alert.alert(owner, "seat-stuck-starting", {"waited": 540})
            owner.session_id = "two"
            alert.alert(owner, "seat-stuck-starting", {"waited": 540})
            rows = [json.loads(l)["delivery"] for l in Path(f"{tmp}/ledger").read_text().splitlines()]
        self.assertEqual(rows, ["queued", "test-suppressed", "suppressed-repeat",
                                "queued", "test-suppressed"])


class RealOwner(mail_tests.ClaudeWakeTests):
    """The real supervisor, a real PTY and a fake Claude that opens the menu."""

    FAKE = r'''#!/usr/bin/env python3
import os,signal,sys,tty
tty.setraw(0)
QUERY=%(query)r
ROWS=%(rows)r
def out(t): os.write(1,t if isinstance(t,bytes) else t.encode())
def box(t=''): out('\x1b[H\x1b[J\u276f '+t+'\r\n'+'\u2500'*8+'\x1b[1A\r\x1b[2C')
def menu():
    out('\x1b[H\x1b[JWhat do you want to do?\r\n\r\n')
    for n,r in enumerate(ROWS,1): out(('\u276f ' if n==row else '  ')+str(n)+'. '+r+'\r\n')
    out('\r\nEnter to confirm \u00b7 Esc to cancel')
relaunched=os.path.exists(%(flag)r)
open(%(flag)r,'w').close()
row=3 if relaunched else 0
draft=''
out('\x1b[?1049h\x1b[2J')
if row: menu()
else: box()
out(QUERY)
while True:
    data=os.read(0,4096)
    if row:
        if data==b'\x1b[A': row-=1; menu()
        elif data==b'\r':
            picked=row; row=0; out('PICKED:%%d;'%%picked); box()
        continue
    if data==b'\r': out('RECEIVED:'+draft+';'); draft=''; box()
    else: draft+=data.decode(); box(draft)
'''

    def start_seat(self):
        import pty, select, signal, subprocess
        runtime, state_home = self.short_dir("rt"), self.short_dir("st")
        home = Path(tempfile.mkdtemp(dir=self.base))
        fake = self.base / "fake-claude"
        fake.write_text(self.FAKE % {"query": TMUX_QUERY, "rows": ROWS, "flag": str(self.base / "ran")})
        fake.chmod(0o755)
        launcher = self.base / "launcher"
        launcher.write_text(
            "#!/usr/bin/env python3\nimport gc,signal,sys,time\n"
            f"sys.path.insert(0,{str(BIN)!r})\nimport mailcortex_claude as c\n"
            # A terminal reply is waiting in the very moment the session binds,
            # as on every real launch; after it the child stays quiet.
            "real,calls=c.pending_terminal,[0]\n"
            "def waiting(o):\n"
            " calls[0]+=o.status=='starting'\n"
            " return calls[0]==1 or real(o)\n"
            "c.pending_terminal=waiting\n"
            "def swap(*_):\n"
            " o=next(o for o in gc.get_objects() if type(o).__name__=='MailOwner')\n"
            " o._hold_for_usage_limit(\"You've hit your 5-hour limit\",turn=True)\n"
            " o.usage_limit_until=time.time()+20\n"
            " assert o._stop_child_for_relaunch()\n o.launch()\n"
            "def limit(*_):\n"
            " o=next(o for o in gc.get_objects() if type(o).__name__=='MailOwner')\n"
            " o._hold_for_usage_limit(\"You've hit your 5-hour limit\",turn=True)\n"
            " o.usage_limit_until=time.time()+5\n"
            "signal.signal(signal.SIGUSR1,limit)\n"
            "signal.signal(signal.SIGUSR2,swap)\nraise SystemExit(c.launch(sys.argv[1:]))\n")
        launcher.chmod(0o755)
        master, slave = pty.openpty()
        tty_name = os.ttyname(slave)
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "XDG_RUNTIME_DIR": str(runtime),
               "XDG_STATE_HOME": str(state_home), "TMUX_PANE": "%1", "MAILCORTEX_CLAUDE_WAKE": "1",
               "CLAUDE_IDLE_REAL_EXECUTABLE": str(fake), "CLAUDE_IDLE_WATCHED_SERVERS": "",
               "CLAUDE_WARM_TEST": "1", "CLAUDE_IDLE_USAGE_RESUME_GRACE_SECONDS": "1",
               "CLAUDE_IDLE_COMPACT_TRANSCRIPT_QUIESCENCE_SECONDS": "1"}
        process = subprocess.Popen([str(launcher)], stdin=slave, stdout=slave, stderr=slave,
                                   env=env, start_new_session=True)
        os.close(slave)

        def cleanup():
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            os.close(master)
        self.addCleanup(cleanup)
        output = bytearray()

        def until(check, seconds):
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.05)[0]:
                    try:
                        output.extend(os.read(master, 65536))
                    except OSError:
                        break
                if check():
                    return True
            return False

        states = lambda: list(runtime.glob("claude-idle-compaction/claude-*/state.json"))
        self.assertTrue(until(lambda: states() and "\u276f".encode() in output, 8), output)
        path = states()[0]
        state = lambda: json.loads(path.read_text())
        first = state()
        transcript = home / "transcript.jsonl"
        transcript.write_text("")
        sid = "b" * 32
        control = Path(first["control_socket"])

        def event(name):
            return self.c.socket_request(control, dict(
                kind="event", channel=first["channel"], event=name, session_id=sid,
                transcript_path=str(transcript), stop_hook_active=False))
        self.assertTrue(event("session-start")["ok"])
        self.assertTrue(until(lambda: state()["status"] == "idle", 5), "first start never settled")
        owner = dict(self.owner, channel=first["channel"], session_id=sid, supervisor_pid=process.pid,
                     supervisor_start_time=first["supervisor_start_time"], epoch=0, pane_tty=tty_name)
        request = dict(self.request(), channel=first["channel"], owner=owner)
        return types.SimpleNamespace(
            until=until, state=state, event=event, output=output, control=control, request=request,
            first=first, signal=lambda name: os.kill(process.pid, getattr(signal, name)))

    def test_a_limit_without_a_relaunch_wakes_the_seat_too(self):
        # Telegram 10480: the turn ended in an error, no Stop ever came.
        seat = self.start_seat()
        self.assertTrue(seat.event("user-prompt-submit")["ok"])
        self.assertTrue(seat.event("stop")["ok"])
        self.assertTrue(seat.event("user-prompt-submit")["ok"])
        self.assertTrue(seat.event("stop-failure")["ok"])
        seat.signal("SIGUSR1")
        self.assertFalse(seat.until(lambda: b"RECEIVED:" in seat.output, 4), "told before the reset")
        self.assertTrue(seat.until(lambda: b"RECEIVED:" in seat.output, 15), "never told")
        seat.until(lambda: False, 6)
        self.assertEqual(bytes(seat.output).count(b"RECEIVED:"), 1)

    def test_relaunch_into_the_menu_then_wake_once_at_the_reset(self):
        seat = self.start_seat()
        until, state, event, output = seat.until, seat.state, seat.event, seat.output
        control, request, first = seat.control, seat.request, seat.first
        seat.signal("SIGUSR2")
        self.assertTrue(until(lambda: state()["pid"] not in (None, first["pid"]), 12), output)
        self.assertTrue(event("session-start")["ok"])
        reset = time.monotonic() + 20
        self.assertTrue(until(lambda: b"PICKED:" in output, 19), output)
        self.assertIn(b"PICKED:1;", output)
        self.assertTrue(until(lambda: state()["status"] == "idle", 4), state()["status"])
        if time.monotonic() < reset - 3:
            self.assertEqual(self.c.socket_request(control, request)["status"], "busy")
            self.assertNotIn(b"RECEIVED:", output)
        self.assertTrue(until(lambda: b"RECEIVED:" in output, 30), output[-600:])
        self.assertTrue(event("user-prompt-submit")["ok"])
        self.assertTrue(event("stop")["ok"])
        request["owner"]["epoch"] = 1
        self.assertTrue(until(lambda: self.c.socket_request(control, request)["status"] == "accepted", 10))
        until(lambda: False, 7)
        text = bytes(output)
        self.assertEqual(text.count(b"RECEIVED:" + warm.USAGE_LIMIT_RESUME_TEXT.encode() + b";"), 1)
        self.assertEqual(text.count(b"RECEIVED:"), 2)
        self.assertEqual(text.count(b"PICKED:"), 1)


# Only the new scenarios: the inherited suite runs from its own file.
for _name in dir(mail_tests.ClaudeWakeTests):
    if _name.startswith("test_"):
        setattr(RealOwner, _name, None)


if __name__ == "__main__":
    unittest.main()
