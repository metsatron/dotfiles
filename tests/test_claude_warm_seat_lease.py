import fcntl
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WT = Path(__file__).resolve().parents[1]
CLAUDE_WARM = WT / "all" / ".local" / "bin" / "claude-warm"
ORG_FILE = WT / "agents-claude-idle-supervisor.org"


def _load_claude_warm():
    loader = importlib.machinery.SourceFileLoader("claude_warm_mod", str(CLAUDE_WARM))
    spec = importlib.util.spec_from_loader("claude_warm_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


CW = _load_claude_warm()


class TestClaudeWarmSeatLease(unittest.TestCase):
    def test_account_choice_requires_title_and_actions(self):
        screen = mock.Mock()
        screen._visible_text.return_value = "This session belongs to another account"
        self.assertFalse(CW.ClaudeScreenClassifier.account_choice_pending(screen))
        screen._visible_text.return_value += "\nExit Claude Code\nChange login"
        self.assertTrue(CW.ClaudeScreenClassifier.account_choice_pending(screen))


    def _enroll_profile(self, root: Path, name: str, org_uuid: str) -> Path:
        p = root / name
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(p, 0o700)
        (p / ".ready").write_text("")
        (p / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": org_uuid}}))
        return p

    def test_two_seat_isolation_and_separate_quota_identity(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True)
            os.chmod(root, 0o700)
            self._enroll_profile(root, "gillean", "org-gillean-111")
            self._enroll_profile(root, "backup", "org-backup-222")
            (root / "seats").mkdir(mode=0o700)
            (root / "seats" / "auryn").mkdir(mode=0o700, parents=True)
            (root / "seats" / "fable").mkdir(mode=0o700, parents=True)
            (root / "seats" / "auryn" / ".active").write_text("gillean")
            (root / "seats" / "fable" / ".active").write_text("backup")

            clean_env = {"HOME": str(home), "CLAUDE_WARM_SEAT": "auryn"}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                lock_a = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "gillean")
                    hash_a = os.environ["CLAUDE_WARM_PRESERVATION_ACCOUNT_HASH"]
                finally:
                    lock_a.close()

            clean_env2 = {"HOME": str(home), "CLAUDE_WARM_SEAT": "fable"}
            with mock.patch.dict(os.environ, clean_env2, clear=True):
                lock_b = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "backup")
                    hash_b = os.environ["CLAUDE_WARM_PRESERVATION_ACCOUNT_HASH"]
                finally:
                    lock_b.close()

            self.assertNotEqual(hash_a, hash_b)

    def test_concurrent_per_seat_lock_isolation(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True)
            os.chmod(root, 0o700)
            self._enroll_profile(root, "gillean", "org-gillean-111")
            (root / "seats").mkdir(mode=0o700)
            (root / "seats" / "auryn").mkdir(mode=0o700, parents=True)
            (root / "seats" / "fable").mkdir(mode=0o700, parents=True)
            (root / "seats" / "auryn" / ".active").write_text("gillean")
            (root / "seats" / "fable" / ".active").write_text("default")

            # Exclusive lock held on auryn blocks auryn, NOT fable
            ex_lock = open(root / "seats" / "auryn" / ".lock", "w+")
            fcntl.flock(ex_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_WARM_SEAT": "auryn"}, clear=True):
                    with self.assertRaises(RuntimeError):
                        CW.bind_claude_profile()
                with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_WARM_SEAT": "fable"}, clear=True):
                    lock_f = CW.bind_claude_profile()
                    self.assertIsNotNone(lock_f)
                    lock_f.close()
            finally:
                ex_lock.close()

    def test_resume_lease_uses_target_while_switch_transaction_remains_locked(self):
        # Nurse Joy retains .switch across operator exit and exact resume, but
        # releases the launch .lock so this real binder can take its shared lease.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True); root.chmod(0o700)
            self._enroll_profile(root, "gillean", "fixture-old")
            self._enroll_profile(root, "backup", "fixture-target")
            seats = root / "seats"; seats.mkdir(mode=0o700)
            seat = seats / "auryn"; seat.mkdir(mode=0o700)
            marker = seat / ".active"; marker.write_text("backup")
            with (seat / ".switch").open("w+") as transaction:
                fcntl.flock(transaction, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch.dict(os.environ, {"HOME":str(home), "CLAUDE_WARM_SEAT":"auryn"}, clear=True):
                    lease = CW.bind_claude_profile()
                    try:
                        self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "backup")
                        self.assertEqual(os.environ["CLAUDE_CONFIG_DIR"], str(root / "backup"))
                        with (seat / ".lock").open("r+") as writer:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        with (seat / ".switch").open("r+") as second_switch:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(second_switch, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        self.assertEqual(marker.read_text(), "backup")
                    finally:
                        lease.close()
                with (seat / ".lock").open("r+") as writer:
                    fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_legacy_host_wide_fallback_preserved(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True)
            os.chmod(root, 0o700)
            self._enroll_profile(root, "gillean", "org-gillean-111")
            (root / ".active").write_text("gillean")

            # No seat env var -> uses legacy host-wide .active & .lock
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                lock = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "gillean")
                    self.assertTrue((root / ".lock").exists())
                finally:
                    lock.close()

            # Seat env var with no per-seat .active -> falls back to host-wide .active
            with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_WARM_SEAT": "auryn"}, clear=True):
                lock2 = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "gillean")
                finally:
                    lock2.close()

    def test_org_to_tangle_parity(self):
        org_text = ORG_FILE.read_text()
        tangled_text = CLAUDE_WARM.read_text()
        self.assertEqual(org_text.split("def claude_seat_name(", 1)[1].split("#+END_SRC", 1)[0].strip(),
                         tangled_text.split("def claude_seat_name(", 1)[1].strip())

    def test_launcher_labels(self):
        for label, seat in (("Opus", "claudeificus"), ("Auryn", "auryn"),
                            ("honey-opus-bot", "bunta"), ("Haiku", "haiku")):
            self.assertEqual(CW.claude_seat_name({"CLAUDE_WARM_HERDR_AGENT": label}), seat)

    def test_startup_switch_is_scoped_to_exact_first_resume(self):
        from contextlib import nullcontext
        sid = "11111111-2222-3333-4444-555555555555"
        s = object.__new__(CW.Supervisor)
        for method in ("_note_lifecycle_event", "_load_preservation", "_record_last_session",
                       "_set_transcript", "_restore_startup_main_idle", "_load_latest_compaction_baseline",
                       "_register_herdr", "_guard_log", "_confirm_offline_success", "_write_state",
                       "_record_transcript_activity", "_mailcortex_refresh_screen", "_main_idle_deadline",
                       "_idle_anchor", "_capture_main_idle_checkpoint"):
            setattr(s, method, mock.Mock(return_value=None))
        s.channel = "test"
        s.transcript_path = Path(sid + ".jsonl")
        s.hold_timer = s.dialog_timer = s.last_normal_stop = s.last_local_input = None
        s.transcript_activity_at = None
        s.compacting = s.recovery_pending = s.recovery_awaiting = s.dirty = False
        s.startup_idle_restored = s.usage_limit_turn_pending = s.mailcortex_input_dirty = False
        s.transcript_partial = False
        s.lifecycle_health = "wired"
        s.last_state_transition = "supervisor-started"
        s.screen_classifier = mock.Mock()
        s.screen_classifier.prompt_input_state.return_value = "empty"
        s.screen_state = "idle"
        s._pty_still_owned = lambda: True
        s._hold_input_pending = s.transcript_gate_active = s._restart_human_input_pending = lambda: False
        event = dict(kind="event", channel="test", event="session-start", session_id=sid)
        for argv in ([], ["--resume", "other"], ["--resume", sid, "-r", sid], ["--resume", sid]):
            s.session_id = None
            s.argv = argv
            self.assertTrue(s._handle_event(event)["ok"])
            self.assertEqual(s._startup_switch_candidate(), argv == ["--resume", sid])
        s.mailcortex_admission_lock = nullcontext()
        s._mailcortex_barrier = nullcontext
        s._restart_source_identity = lambda: ("source", 1)
        s.restart_exit_reservation = None
        msg = dict(kind="control", channel="test", command="restart-prepare",
                   protocol="claude.owner.resume-switch.v1", expected_epoch=0,
                   expected_session_id=sid, expected_supervisor_pid=os.getpid())
        with mock.patch.object(CW, "transcript_has_open_tool_use", return_value=False):
            self.assertEqual(s._restart_exit_guard(), "main-not-idle")
            prepared = s._handle_control(msg)
            self.assertTrue(prepared["ok"], prepared)
            self.assertEqual(s.status, "starting")
            self.assertEqual(s.completed_turn_epoch, 0)
            s.turn_open = True
            result = s._handle_control(dict(msg, command="restart-exit", token=prepared["token"]))
            self.assertEqual(result["error"], "startup-resume-not-quiet")
            s.turn_open = False
            s.master_fd = 999
            s.pid = 555
            s._exit_via_pty = mock.Mock(return_value={})
            s._child_has_exited = lambda: True
            with mock.patch.object(CW, "write_all") as write:
                prepared = s._handle_control(msg)
                result = s._handle_control(dict(msg, command="restart-exit", token=prepared["token"]))
                self.assertTrue(result["exited"])
                write.assert_called_once_with(999, b"/exit\r")
            s.screen_classifier.prompt_input_state.return_value = "nonempty"
            self.assertEqual(s._restart_exit_guard(True), "prompt-not-empty-idle")
            s._restart_human_input_pending = lambda: True
            self.assertEqual(s._restart_exit_guard(True), "startup-resume-not-quiet")
            s._handle_event(event)
            self.assertFalse(s._startup_switch_candidate())
