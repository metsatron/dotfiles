#!/usr/bin/env python3
"""Tests for CLAUDE_IDLE_COMPACT_MODE=deterministic in claude-warm.

No real process is forked, no real ~/.claude session is read or written: pty.fork,
os.execvpe, the child stop and launch are all faked, and every path the pass
touches is under a temporary directory (CLAUDE_PROJECTS_DIR /
CLAUDE_IDLE_COMPACT_STATE_DIR are the production overrides the tests drive).

Run: python3 test-offline-compact-mode.py
"""
from __future__ import annotations

import shutil
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys

# These tests specify the FOLD engine's install contract through claude-warm.
# claude-warm's default strategy became "index" (Telegram 13057); pin "fold"
# here before claude-warm is loaded so every fold assertion stays as written.
os.environ.setdefault("CLAUDE_IDLE_COMPACT_STRATEGY", "fold")
import tempfile
import time
import types
import unittest
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[5]
WARM = ROOT / "all/.local/bin/claude-warm"
MODULE = ROOT / "all/.local/lib/dotcortex/offline_compact.py"
LANDED_TOOL = Path(
    os.environ.get(
        "COMPACT_OFFLINE_TOOL",
        "/home/metsatron/HelmCortex/FORGE/scripts/context_retention/compact_offline.py",
    )
)

SESSION = "123e4567-e89b-42d3-a456-426614174000"

# The compaction engine is imported once; the supervisor loads the same file in
# production through CLAUDE_WARM_OFFLINE_COMPACT_MODULE / the lib path.
os.environ.setdefault("CLAUDE_WARM_OFFLINE_COMPACT_MODULE", str(MODULE))


def load_module(path: Path, name: str):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    # dataclass() resolves annotations via sys.modules[cls.__module__].
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def read_written(fd: int) -> bytes:
    os.set_blocking(fd, False)
    try:
        return os.read(fd, 8192)
    except BlockingIOError:
        return b""


def build_transcript(
    path: Path,
    *,
    big: int = 10,
    tail: int = 60,
    tool_chars: int = 120_000,
    human_chars: int = 0,
    session_id: str = SESSION,
) -> list[dict]:
    """Write a synthetic transcript: big tool_result records, then a protected tail."""
    rows = []
    previous = None
    for index in range(big + tail):
        uid = str(uuid.uuid4())
        row = {
            "type": "user" if index % 2 == 0 else "assistant",
            "uuid": uid,
            "parentUuid": previous,
            "sessionId": session_id,
            "timestamp": "2026-11-18T09:%02d:%02dZ" % (index // 60, index % 60),
        }
        if index < big:
            blocks = [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_%d" % index,
                    "content": "first line of output %d\n" % index + "x" * tool_chars,
                }
            ]
            if human_chars:
                blocks.append({"type": "text", "text": "operator note %d: " % index + "y" * human_chars})
            row["message"] = {"role": "user", "content": blocks}
        else:
            row["message"] = {
                "role": "assistant",
                "content": [{"type": "text", "text": "closing note %d" % index}],
            }
        rows.append(row)
        previous = uid
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return rows


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    def __call__(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))

    def names(self) -> list[str]:
        return [name for name, _fields in self.events]

    def find(self, name: str) -> list[dict]:
        return [fields for event, fields in self.events if event == name]


class Harness:
    """A Supervisor built without __init__, with every side effect faked."""

    def __init__(self, warm, tmp: Path, *, mode: str, usage_limit_until=None, tokens=300_000):
        # Accelerate mechanics only. NoCountdownTests restores production3300s.
        warm.CACHE_WINDOW_COMPACT_SECONDS = 60
        self.tmp = tmp
        self.projects = tmp / "projects"
        self.project = self.projects / "-home-agent-work"
        self.project.mkdir(parents=True)
        self.state_dir = tmp / "state"
        self.transcript = self.project / ("%s.jsonl" % SESSION)
        self.rows = build_transcript(self.transcript)

        obj = warm.Supervisor.__new__(warm.Supervisor)
        obj.enabled = True
        obj.status = "idle"
        obj.compacting = False
        obj.session_id = SESSION
        obj.channel = "claude-" + "a" * 32
        obj.dirty = True
        obj.usage_limit_until = usage_limit_until
        obj.current_tokens = tokens
        obj.current_model = "claude-test"
        obj.post_compact_baseline_tokens = 0
        obj.post_compact_baseline_at = None
        obj.last_normal_stop = time.time() - 4000  # main-idle mechanics fixture
        obj.last_lifecycle_activity = None
        obj.last_local_input = None
        obj.transcript_activity_at = None
        obj.transcript_path = self.transcript
        obj.transcript_project_dir = self.project
        obj.transcript_gate_blocked = False
        obj.transcript_gate_blocked_at = None
        obj.transcript_quiescence_deadline = None
        obj.transcript_baseline = None
        obj.transcript_inode = None
        obj.transcript_offset = 0
        obj.transcript_partial = b""
        obj.recovery_pending = False
        obj.recovery_callable = None
        obj.recovery_command = None
        obj.recovery_ignore_next_stop = False
        obj.recovery_awaiting = False
        obj.recovery_command_inflight = False
        obj.recovery_expected_stop = False
        obj.preservation_state = None
        obj.preservation_request_id = None
        obj.cache_ttl_seconds = 3600
        # The idle window this fixture used to reach the pass by size alone is
        # now the cold-boundary trigger's input: 100s idle against a 60s
        # compact-before window is a COLD cache, so the mechanics tests keep
        # testing the pass rather than the trigger.  The trigger tests set their
        # own values.
        obj.cache_idle_seconds = 60
        # A precomputed harness keeps these tests independent of this host's
        # instruction files; the harness tests supply their own numbers.
        obj.harness_baseline_cache = {
            "harness_tokens": 0,
            "harness_source": "test-fixture",
            "harness_files": [],
        }
        obj.watched_servers = ()
        obj.development_channel_opt_ins = ()
        obj.accepted_development_channels = ()
        obj.development_channel_acceptance_closed_reason = None
        obj.timer_generation = 0
        obj.timer_deadline = None
        obj.timer_kind = None
        obj.last_gate_rejection_reason = None
        obj.last_cancellation_reason = None
        obj.last_state_transition = None
        obj.last_injection_result = None
        obj.compaction_requested_at = None
        obj.compaction_ignore_next_stop = False
        obj.compact_mode = mode
        obj.compact_projects_dir = self.projects
        obj.offline_compact_root = self.state_dir
        obj.offline_compact_ceiling = 70_000
        obj.offline_compact_chars_per_token = 4.0
        obj.offline_compact_stage = None
        obj.session_override = None
        obj.state_root = self.state_dir  # D3a: a --settings FILE is verified, never copied here
        obj.herdr = types.SimpleNamespace(agent=None)  # real Stop now checkpoints private idle evidence
        obj.rearm_count = 0
        obj.offline_compact_retry_count = 0  # D4a
        # Round 7 fixture fields, mirroring Supervisor.__init__.
        obj.turn_open = False
        obj.activity_only_active = False
        obj.offline_refusal_recheck_count = 0
        obj.offline_refusal_reasons = []
        obj.offline_stall_due_at = None
        obj.cache_profile = "long"
        obj.current_context_window_tokens = None
        obj.lifecycle_health = "wired"
        obj.completed_turn_epoch = 0
        obj.argv = ["claude", "--resume", SESSION]
        obj.decider_mod_path = tmp / "no-mod"
        obj.pid = os.getpid()  # a live pid, so child_alive() passes without forking
        obj.child_status = None
        obj.child_tty = None
        obj.child_tty_device = None
        obj.mailcortex_input_dirty = False
        obj._pty_still_owned = lambda: True
        obj.screen_classifier = type("EmptyPrompt", (), {"prompt_input_state": lambda _: "empty"})()
        obj._injection_idle_boundary = lambda purpose: 0
        obj._idle_window_open = lambda: False
        obj._read_snapshot = lambda: ({}, None)
        obj._refresh_cache_policy_for_action = lambda: True
        obj._gate_reason = lambda purpose: None
        obj._decider_summary_ready = lambda: False
        obj.rearm = lambda *args, **kwargs: None
        obj._debug = lambda *args, **kwargs: None
        obj.guard = Recorder()
        obj._guard_log = obj.guard
        obj._write_state = lambda: None
        obj.launches = []
        obj.stops = 0
        obj.launch = self.fake_launch
        obj._stop_child_for_relaunch = self.fake_stop
        read_fd, write_fd = os.pipe()
        self.read_fd = read_fd
        self.write_fd = write_fd
        obj.master_fd = write_fd
        self.obj = obj

    def fake_launch(self):
        self.obj.launches.append(self.obj._child_argv())
        self.obj.pid = 4242

    def fake_stop(self):
        self.obj.stops += 1
        self.obj.pid = None
        return True

    def installed_sessions(self) -> list[Path]:
        return sorted(
            path
            for path in self.project.glob("*.jsonl")
            if path.name != self.transcript.name
        )

    @property
    def stops(self) -> int:
        return self.obj.stops

    def close(self) -> None:
        os.close(self.read_fd)
        os.close(self.write_fd)


class AlarmLeakGuard(unittest.TestCase):
    """Round 6 (test-alarm leak): this suite runs claude-warm, whose alarm
    events page the operator through TELEGRAM_STATE_DIR /
    CLAUDE_IDLE_ALERT_STATE_DIR / CLAUDE_WARM_HERDR_AGENT inherited from the
    environment.  Every test clears them, ledgers locally into a temp file,
    and records any outward HTTP request; a cleanup asserts at the end that
    operator_alert sent nothing outward."""

    def setUp(self):
        super().setUp()
        self._alarm_env = mock.patch.dict(os.environ, {})
        self._alarm_env.start()
        self.addCleanup(self._alarm_env.stop)
        for var in ("TELEGRAM_STATE_DIR", "CLAUDE_IDLE_ALERT_STATE_DIR", "CLAUDE_WARM_HERDR_AGENT"):
            os.environ.pop(var, None)
        # Spawned claude-warm children inherit this, so operator_alert refuses to page from them too.
        os.environ["CLAUDE_WARM_TEST"] = "1"
        self._alarm_ledger = tempfile.TemporaryDirectory()
        self.addCleanup(self._alarm_ledger.cleanup)
        os.environ["CLAUDE_IDLE_ALERT_LEDGER"] = str(
            Path(self._alarm_ledger.name) / "operator-alerts.jsonl")
        self.outward_requests = []
        self._real_urlopen = urllib.request.urlopen

        def _record_outward(request, timeout=None):
            self.outward_requests.append(getattr(request, "full_url", str(request)))
            raise OSError("test guard: outward alarm send refused")

        urllib.request.urlopen = _record_outward
        self.addCleanup(setattr, urllib.request, "urlopen", self._real_urlopen)
        self.addCleanup(self._assert_nothing_paged_outward)

    def _assert_nothing_paged_outward(self):
        self.assertEqual(self.outward_requests, [],
                         "operator_alert sent a request outward during a test")


class OfflineCompactModeTests(AlarmLeakGuard):
    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_offline_compact")
        # The SAME module object the supervisor loads: patching it in a test must
        # affect the code under test, not a second copy of the file.
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def harness(self, **kwargs) -> Harness:
        harness = Harness(self.warm, self.tmp, **kwargs)
        self.harnesses.append(harness)
        return harness

    # -- 1. the mode is always deterministic; native is refused -------------

    def test_default_mode_is_deterministic_and_native_env_is_refused(self):
        saved = os.environ.get("CLAUDE_IDLE_COMPACT_MODE")
        try:
            cases = (
                (None, "deterministic"),
                ("", "deterministic"),
                ("native", "deterministic"),
                ("NATIVE", "deterministic"),
                ("300k", "deterministic"),
                ("deterministic", "deterministic"),
                (" deterministic ", "deterministic"),
            )
            for value, expected in cases:
                if value is None:
                    os.environ.pop("CLAUDE_IDLE_COMPACT_MODE", None)
                else:
                    os.environ["CLAUDE_IDLE_COMPACT_MODE"] = value
                self.assertEqual(self.warm.compaction_mode(), expected, value)
        finally:
            if saved is None:
                os.environ.pop("CLAUDE_IDLE_COMPACT_MODE", None)
            else:
                os.environ["CLAUDE_IDLE_COMPACT_MODE"] = saved
        self.assertEqual(self.warm.OFFLINE_COMPACT_MODES, frozenset({"deterministic"}))

    def test_a_failed_pass_never_injects_anything_into_the_pty(self):
        harness = self.harness(mode="deterministic", usage_limit_until=None)
        obj = harness.obj
        real_compact = self.module.compact

        def boom(*args, **kwargs):
            raise RuntimeError("compactor exploded")

        self.module.compact = boom
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.compact = real_compact

        # the deterministic failure is the end of the road: no /compact, no
        # /compact decider-local-only, no waiting, no native fallback
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(obj.session_id, SESSION)
        self.assertEqual(harness.stops, 0)
        self.assertEqual(obj.launches, [])
        # D4a: the failure arms exactly ONE bounded retry (60 s), deterministic only
        self.assertIsNotNone(obj.timer_deadline)
        self.assertEqual(obj.timer_kind, "compact")
        self.assertEqual(obj.offline_compact_retry_count, 1)
        self.assertLessEqual(obj.timer_deadline - time.time(), 60.0 + 5)
        rearmed = [f for e, f in obj.guard.events if e == "rearmed"]
        self.assertTrue(rearmed and rearmed[-1]["reason"] == "offline-compact-retry:1")
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "compactor-error:RuntimeError")
        for event in (
            "offline-compact:native-fallback",
            "offline-compact:waiting",
            "injection-attempted",
            "compaction-requested",
        ):
            self.assertNotIn(event, obj.guard.names())
        # the failure still alarms the operator: _guard_offline("failed", ...)
        # logs offline-compact:failed, which _guard_log routes to operator_alert
        self.assertIn("offline-compact:failed", self.warm.OPERATOR_ALERT_EVENTS)

    def test_child_argv_disables_idle_compaction_via_settings(self):
        """No --settings flag: the three required keys are added inline (D3a)."""
        harness = self.harness(mode="deterministic")
        argv = harness.obj._child_argv()
        self.assertIn("--settings", argv)
        payload = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(
            payload,
            {
                "idleCompaction": False,
                "autoCompactEnabled": False,
                "precomputeCompactionEnabled": False,
                "env": {"DISABLE_AUTO_COMPACT": "1", "DISABLE_COMPACT": "1"},
            },
        )
        self.assertEqual(argv.count("--settings"), 1)

    def test_child_argv_merges_inline_json_settings_keeping_existing_keys(self):
        """D3a: an inline --settings JSON is parsed, the three keys override, the
        rest (e.g. hooks) is kept, and the flag is re-serialised in place."""
        harness = self.harness(mode="deterministic")
        obj = harness.obj
        obj.argv = [
            "claude",
            "--settings",
            '{"hooks": {"Stop": [{"x": 1}]}, "idleCompaction": true}',
            "--resume",
            SESSION,
        ]
        argv = obj._child_argv()
        self.assertEqual(argv.count("--settings"), 1)
        payload = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(payload["hooks"], {"Stop": [{"x": 1}]})
        self.assertEqual(payload["idleCompaction"], False)
        self.assertEqual(payload["autoCompactEnabled"], False)
        self.assertEqual(payload["precomputeCompactionEnabled"], False)
        self.assertNotIn("idle-compaction-settings-present", obj.guard.names())

    def test_child_argv_verifies_a_settings_file_and_never_copies_it(self):
        """D3a round 5 (blocking): a --settings FILE is only READ and VERIFIED --
        never written, never copied into a seat-writable merged file.  The argv
        keeps the original path and the source stays byte-identical; the three
        keys must be false in the file itself."""
        harness = self.harness(mode="deterministic")
        obj = harness.obj
        source = self.tmp / "template.json"
        source.write_text(
            json.dumps(
                {
                    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "claude-hook-stop"}]}]},
                    "env": {"X": "1"},
                    "idleCompaction": False,
                    "autoCompactEnabled": False,
                    "precomputeCompactionEnabled": False,
                }
            ),
            encoding="utf-8",
        )
        os.chmod(source, 0o444)
        before = source.read_bytes()
        obj.argv = ["claude", "--settings=" + str(source), "--resume", SESSION]
        argv = obj._child_argv()
        flags = [a for a in argv if a == "--settings" or a.startswith("--settings=")]
        self.assertEqual(flags, ["--settings=" + str(source)])
        self.assertEqual(source.read_bytes(), before)
        self.assertEqual(os.stat(source).st_mode & 0o777, 0o444)
        self.assertEqual(list(self.tmp.glob("**/*child-settings*")), [])
        self.assertNotIn("idle-compaction-settings-missing", obj.guard.names())
        self.assertNotIn("idle-compaction-settings-unreadable", obj.guard.names())
        obj.argv = ["claude", "--settings", str(source), "--resume", SESSION]
        argv = obj._child_argv()
        self.assertEqual(argv[argv.index("--settings") + 1], str(source))
        self.assertEqual(list(self.tmp.glob("**/*child-settings*")), [])

    def test_child_argv_refuses_a_settings_file_missing_the_required_keys(self):
        """D3a round 5 (blocking): a --settings FILE without any of the three
        keys set to false refuses the launch and raises the
        idle-compaction-settings-missing alarm naming the missing keys; no
        merged copy is written anywhere."""
        harness = self.harness(mode="deterministic")
        obj = harness.obj
        source = self.tmp / "hooks-template.json"
        source.write_text(
            json.dumps(
                {
                    "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "claude-hook-stop"}]}]},
                    "idleCompaction": True,
                }
            ),
            encoding="utf-8",
        )
        obj.argv = ["claude", "--settings", str(source), "--resume", SESSION]
        with self.assertRaises(Exception):
            obj._child_argv()
        events = obj.guard.find("idle-compaction-settings-missing")
        self.assertEqual(len(events), 1, obj.guard.events)
        self.assertEqual(
            set(events[0]["missing"]),
            {"idleCompaction", "autoCompactEnabled", "precomputeCompactionEnabled"},
        )
        self.assertIn(str(source), events[0]["file"])
        self.assertIn("idle-compaction-settings-missing", self.warm.OPERATOR_ALERT_EVENTS)
        self.assertEqual(list(self.tmp.glob("**/*child-settings*")), [])
        for bad in (0, "false", None, 1):
            source.write_text(
                json.dumps(
                    {"idleCompaction": bad, "autoCompactEnabled": False, "precomputeCompactionEnabled": False}
                ),
                encoding="utf-8",
            )
            with self.assertRaises(Exception):
                obj._child_argv()
        self.assertEqual(len(obj.guard.find("idle-compaction-settings-missing")), 5)
        self.assertEqual(list(self.tmp.glob("**/*child-settings*")), [])

    def test_child_argv_refuses_a_settings_with_a_non_dict_env(self):
        """Round 5 nit: a non-dict "env" value raises SettingsUnreadable, so the
        idle-compaction-settings-unreadable alarm fires, not a bare TypeError --
        for inline JSON and for a FILE alike."""
        harness = self.harness(mode="deterministic")
        obj = harness.obj
        obj.argv = ["claude", "--settings", '{"env": [1, 2]}', "--resume", SESSION]
        with self.assertRaises(Exception) as raised:
            obj._child_argv()
        self.assertIn("SettingsUnreadable", type(raised.exception).__name__)
        source = self.tmp / "env-list.json"
        source.write_text(
            '{"env": "x", "idleCompaction": false, "autoCompactEnabled": false, "precomputeCompactionEnabled": false}',
            encoding="utf-8",
        )
        obj.argv = ["claude", "--settings", str(source), "--resume", SESSION]
        with self.assertRaises(Exception) as raised:
            obj._child_argv()
        self.assertIn("SettingsUnreadable", type(raised.exception).__name__)
        events = obj.guard.find("idle-compaction-settings-unreadable")
        self.assertEqual(len(events), 2, obj.guard.events)
        self.assertEqual(events[-1]["detail"], "env-not-an-object")
        self.assertIn(str(source), events[-1]["file"])
        self.assertEqual(list(self.tmp.glob("**/*child-settings*")), [])

    def test_child_argv_refuses_an_unreadable_settings_file(self):
        """D3a: an unreadable/unparseable --settings source refuses the launch
        (raises) and alarms via idle-compaction-settings-unreadable."""
        harness = self.harness(mode="deterministic")
        obj = harness.obj
        missing = self.tmp / "no-such-settings.json"
        obj.argv = ["claude", "--settings", str(missing), "--resume", SESSION]
        with self.assertRaises(Exception):
            obj._child_argv()
        events = obj.guard.find("idle-compaction-settings-unreadable")
        self.assertTrue(events, obj.guard.events)
        self.assertIn(str(missing), events[-1]["file"])
        self.assertIn("idle-compaction-settings-unreadable", self.warm.OPERATOR_ALERT_EVENTS)
        obj.argv = ["claude", "--settings", "{not json", "--resume", SESSION]
        with self.assertRaises(Exception):
            obj._child_argv()
        self.assertEqual(len(obj.guard.find("idle-compaction-settings-unreadable")), 2)

    # -- 2. deterministic installs a compacted copy, never writes /compact -

    def test_deterministic_installs_compacted_session_and_never_writes_compact(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        source_digest = hashlib.sha256(harness.transcript.read_bytes()).hexdigest()

        self.assertTrue(obj.attempt(command="/compact", purpose="compact"))

        # nothing reached the PTY
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertNotIn("injection-attempted", obj.guard.names())

        installed = harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        new_session = installed[0].stem
        self.assertNotEqual(new_session, SESSION)
        self.assertEqual(str(uuid.UUID(new_session, version=4)), new_session)
        self.assertEqual(stat.S_IMODE(installed[0].stat().st_mode), 0o600)

        records = [json.loads(line) for line in installed[0].read_text().splitlines() if line.strip()]
        self.assertEqual(len(records), len(harness.rows))
        self.assertTrue(all(record["sessionId"] == new_session for record in records))

        # chain preserved, identity preserved, source untouched
        source_chain = self.module.parent_chain(harness.rows)
        installed_chain = self.module.parent_chain(records)
        self.assertEqual(len(installed_chain), len(source_chain))
        self.assertEqual(installed_chain, source_chain)
        self.assertEqual(
            [record["uuid"] for record in records], [row["uuid"] for row in harness.rows]
        )
        self.assertEqual(
            hashlib.sha256(harness.transcript.read_bytes()).hexdigest(), source_digest
        )

        # the oversized tool output was elided, the session is under the ceiling
        compacted = json.loads(
            next(
                iter(
                    Path(obj.offline_compact_root).glob("*/*/archive/compaction-report.json")
                )
            ).read_text()
        )
        self.assertGreater(compacted["est_tokens_before"], 70_000)
        self.assertLessEqual(compacted["est_tokens_after"], 70_000)
        self.assertTrue(compacted["ceiling_met"])
        self.assertEqual(compacted["index_entries"], compacted["elided_blocks"])
        self.assertGreater(compacted["index_entries"], 0)
        self.assertEqual(
            compacted["index_entries"], compacted["selected_for_elision"]
        )
        self.assertEqual(
            compacted["elided_blocks"] + compacted["kept_verbatim"],
            compacted["elidable_candidates"],
        )

        # the seat moved to the new session and relaunched on it
        self.assertEqual(obj.session_id, new_session)
        self.assertEqual(obj.session_override, new_session)
        self.assertEqual(harness.stops, 1)
        self.assertEqual(len(obj.launches), 1)
        self.assertIn("--resume", obj.launches[0])
        self.assertEqual(obj.launches[0][obj.launches[0].index("--resume") + 1], new_session)
        self.assertFalse(obj.dirty)
        self.assertIn("offline-compact:relaunched", obj.guard.names())
        self.assertTrue(
            any(fields.get("session") == new_session for fields in obj.guard.find("offline-compact:installed"))
        )

    # -- 3. a human-words change refuses and leaves the seat alone --------

    def test_deterministic_human_words_change_refuses_without_compact(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        real_compact = self.module.compact

        def dishonest(source, out, archive, **kwargs):
            result = real_compact(source, out, archive, **kwargs)
            result.report["human_words_changed"] = 1
            # round 5: the gate reads the KEY SETS, so the dishonest report adds
            # a changed key that was never relocated
            result.report["human_words_changed_keys"] = (
                result.report.get("human_words_changed_keys", []) + ["dishonest-uuid:0"]
            )
            return result

        self.module.compact = dishonest
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.compact = real_compact

        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(obj.session_id, SESSION)
        self.assertEqual(harness.stops, 0)
        self.assertEqual(obj.launches, [])
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "human-words-changed")

    # -- 3a. operator ruling Telegram 10666: a human word may RELOCATE ------

    def test_fold_prose_defaults_to_1_and_env_zero_turns_it_off(self):
        saved = os.environ.pop("CLAUDE_IDLE_COMPACT_FOLD_PROSE", None)
        try:
            fresh = load_module(WARM, "claude_warm_fold_prose_default")
            self.assertEqual(fresh.OFFLINE_COMPACT_FOLD_PROSE, 1)
            os.environ["CLAUDE_IDLE_COMPACT_FOLD_PROSE"] = "0"
            off = load_module(WARM, "claude_warm_fold_prose_env_off")
            self.assertEqual(off.OFFLINE_COMPACT_FOLD_PROSE, 0)
            os.environ["CLAUDE_IDLE_COMPACT_FOLD_PROSE"] = "1"
            on = load_module(WARM, "claude_warm_fold_prose_env_on")
            self.assertEqual(on.OFFLINE_COMPACT_FOLD_PROSE, 1)
        finally:
            if saved is None:
                os.environ.pop("CLAUDE_IDLE_COMPACT_FOLD_PROSE", None)
            else:
                os.environ["CLAUDE_IDLE_COMPACT_FOLD_PROSE"] = saved

    def write_human_prose_transcript(self, harness, *, human_chars=150_000, tool_chars=40_000, big=6, tail=40):
        """His words sit in user records as ONE big text block next to tool
        output; assistant records carry tool output only, so the only blocks
        that relocate are human ones (human_words_changed == relocated)."""
        rows = []
        previous = None
        for index in range(big + tail):
            uid = str(uuid.uuid4())
            role = "user" if index % 2 == 0 else "assistant"
            row = {
                "type": role,
                "uuid": uid,
                "parentUuid": previous,
                "sessionId": SESSION,
                "timestamp": "2026-11-28T09:%02d:%02dZ" % (index // 60, index % 60),
            }
            if index < big:
                blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_%d" % index,
                        "content": "out %d " % index + "x" * tool_chars,
                    }
                ]
                if role == "user":
                    blocks.append(
                        {"type": "text", "text": "operator words %d: " % index + "y" * human_chars}
                    )
            else:
                blocks = [{"type": "text", "text": "closing note %d" % index}]
            row["message"] = {"role": role, "content": blocks}
            rows.append(row)
            previous = uid
        harness.transcript.write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
        harness.rows = rows
        return rows

    def relocation_report(self, obj):
        return json.loads(
            next(
                iter(Path(obj.offline_compact_root).glob("*/*/archive/compaction-report.json"))
            ).read_text()
        )

    def test_relocation_only_passes_the_install_gate(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        self.write_human_prose_transcript(harness)
        saved_fold = self.warm.OFFLINE_COMPACT_FOLD_PROSE
        self.warm.OFFLINE_COMPACT_FOLD_PROSE = 1
        try:
            self.assertTrue(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.warm.OFFLINE_COMPACT_FOLD_PROSE = saved_fold
        self.assertEqual(read_written(harness.read_fd), b"")
        installed = harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        report = self.relocation_report(obj)
        self.assertTrue(report["fold_prose"])
        self.assertGreater(report["human_blocks_relocated"], 0)
        self.assertEqual(report["human_words_changed"], report["human_blocks_relocated"])
        # round 5: the compactor reports the changed and relocated blocks as
        # stable keys (record uuid plus block index) and the sets are EQUAL
        self.assertGreater(len(report["human_blocks_relocated_keys"]), 0)
        self.assertEqual(
            set(report["human_words_changed_keys"]), set(report["human_blocks_relocated_keys"])
        )
        for key in report["human_words_changed_keys"]:
            self.assertRegex(key, r"^[0-9a-f-]{36}:-?\d+$")
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(report["human_relocation_mismatch"], [])
        self.assertIn("offline-compact:installed", obj.guard.names())

    def test_relocated_block_missing_from_index_fails_the_gate(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        self.write_human_prose_transcript(harness)
        saved_fold = self.warm.OFFLINE_COMPACT_FOLD_PROSE
        self.warm.OFFLINE_COMPACT_FOLD_PROSE = 1
        real_body = self.module.ElisionIndex.body
        missing = set()

        def body_gone(self_index, key):
            text = real_body(self_index, key)
            if isinstance(text, str) and "operator words" in text:
                missing.add(key)
                return None
            return text

        self.module.ElisionIndex.body = body_gone
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.ElisionIndex.body = real_body
            self.warm.OFFLINE_COMPACT_FOLD_PROSE = saved_fold
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(obj.session_id, SESSION)
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "human-words-changed")
        report = self.relocation_report(obj)
        self.assertTrue(missing)
        self.assertEqual(set(report["human_relocation_missing"]), missing)

    def test_index_body_one_byte_off_fails_the_gate(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        self.write_human_prose_transcript(harness)
        saved_fold = self.warm.OFFLINE_COMPACT_FOLD_PROSE
        self.warm.OFFLINE_COMPACT_FOLD_PROSE = 1
        real_body = self.module.ElisionIndex.body
        lied = {}

        def body_lies(self_index, key):
            text = real_body(self_index, key)
            if isinstance(text, str) and "operator words" in text:
                if key not in lied:
                    lied[key] = text
                return text[:-1] + ("X" if text[-1] != "X" else "Y")
            return text

        self.module.ElisionIndex.body = body_lies
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.ElisionIndex.body = real_body
            self.warm.OFFLINE_COMPACT_FOLD_PROSE = saved_fold
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "human-words-changed")
        report = self.relocation_report(obj)
        self.assertTrue(lied)
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(set(report["human_relocation_mismatch"]), set(lied))

    def test_human_word_edited_in_place_fails_the_gate(self):
        """An edit (not a relocation) shows up as changed words BEYOND the
        relocated count: the engine itself passes, the INSTALL GATE refuses."""
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        self.write_human_prose_transcript(harness)
        saved_fold = self.warm.OFFLINE_COMPACT_FOLD_PROSE
        self.warm.OFFLINE_COMPACT_FOLD_PROSE = 1
        real_compact = self.module.compact

        def edited(source, out, archive, **kwargs):
            result = real_compact(source, out, archive, **kwargs)
            result.report["human_words_changed"] = result.report["human_blocks_relocated"] + 1
            # round 5: the in-place edit shows up as a changed key that is NOT in
            # the relocated set (equal counts, different sets -> refuse)
            result.report["human_words_changed_keys"] = (
                result.report["human_blocks_relocated_keys"] + ["edited-uuid:0"]
            )
            return result

        self.module.compact = edited
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.compact = real_compact
            self.warm.OFFLINE_COMPACT_FOLD_PROSE = saved_fold
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(obj.session_id, SESSION)
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "human-words-changed")

    def test_human_relocation_gate_logic(self):
        mod = self.warm._compaction_settings_module()
        self.assertIsNotNone(mod)
        accept = mod.human_relocation_accepted
        empty = {"human_relocation_missing": [], "human_relocation_mismatch": []}
        # round 5: the gate is a PROOF over the key sets, not a count
        self.assertTrue(accept({"human_words_changed_keys": [], "human_blocks_relocated_keys": [], **empty}))
        self.assertTrue(
            accept(
                {
                    "human_words_changed_keys": ["u1:0", "u2:3"],
                    "human_blocks_relocated_keys": ["u2:3", "u1:0"],
                    **empty,
                }
            )
        )
        # a report without the key sets fails closed (counts alone are no proof)
        self.assertFalse(accept({}))
        self.assertFalse(accept({"human_words_changed": 0, "human_blocks_relocated": 0, **empty}))
        self.assertFalse(accept({"human_words_changed": 3, "human_blocks_relocated": 3, **empty}))
        # edited in place, not relocated
        self.assertFalse(
            accept(
                {
                    "human_words_changed_keys": ["u1:0"],
                    "human_blocks_relocated_keys": [],
                    **empty,
                }
            )
        )
        self.assertFalse(
            accept(
                {
                    "human_words_changed_keys": ["u1:0", "u2:1"],
                    "human_blocks_relocated_keys": ["u2:1"],
                    **empty,
                }
            )
        )
        # round 5 regression: an in-place edit of one block combined with a
        # relocation of another, with EQUAL counts -- the sets differ, so it
        # must refuse even though human_words_changed == human_blocks_relocated
        self.assertFalse(
            accept(
                {
                    "human_words_changed_keys": ["u1:0", "u2:0"],
                    "human_blocks_relocated_keys": ["u2:0", "u3:0"],
                    "human_words_changed": 2,
                    "human_blocks_relocated": 2,
                    **empty,
                }
            )
        )
        # relocated but missing from the index
        self.assertFalse(
            accept(
                {
                    "human_words_changed_keys": ["u1:0"],
                    "human_blocks_relocated_keys": ["u1:0"],
                    "human_relocation_missing": ["r0-1"],
                    "human_relocation_mismatch": [],
                }
            )
        )
        # relocated, present, but one byte off
        self.assertFalse(
            accept(
                {
                    "human_words_changed_keys": ["u1:0"],
                    "human_blocks_relocated_keys": ["u1:0"],
                    "human_relocation_missing": [],
                    "human_relocation_mismatch": ["r0-1"],
                }
            )
        )
        # a missing lib / garbled report fails closed
        self.assertFalse(accept(None))
        self.assertFalse(accept("human-words-changed"))

    # -- 4. a shorter post-compaction chain refuses the swap --------------

    def test_deterministic_shorter_chain_refuses(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        real_chain = self.module.parent_chain

        def truncated(records):
            chain = real_chain(records)
            # Only the INSTALLED copy (rewritten to the new session id) loses
            # records: the compactor's own checks stay honest.
            if records and records[0].get("sessionId") != SESSION:
                return chain[:-3]
            return chain

        self.module.parent_chain = truncated
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.parent_chain = real_chain

        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [], "the installed copy must be removed")
        self.assertEqual(obj.session_id, SESSION)
        self.assertEqual(harness.stops, 0)
        self.assertEqual(obj.launches, [])
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "chain-mismatch")

    def test_source_changed_at_stop_relaunch_removes_the_installed_jsonl(self):
        """Round 5 (item 3 defect): when the source changes while the child is
        stopping, the restore path relaunches the OLD session and must unlink the
        installed new-session JSONL, like every other post-install failure path
        -- no stray JSONL may remain for --continue or the resume picker."""
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        mod = self.warm._compaction_settings_module()
        real = mod.source_digest_matches
        mod.source_digest_matches = lambda source, digest: False  # the source "changed" at the stop
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            mod.source_digest_matches = real
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures)
        self.assertEqual(failures[-1]["reason"], "source-changed-at-stop")
        self.assertEqual(obj.session_id, SESSION)  # the old session is restored ...
        self.assertEqual(len(obj.launches), 1)  # ... and relaunched
        self.assertEqual(
            harness.installed_sessions(), [], "no stray new-session JSONL may remain"
        )
        self.assertEqual(read_written(harness.read_fd), b"")

    # -- 5. usage-limited: no /compact is attempted at all ----------------

    def test_deterministic_usage_limited_never_attempts_compact(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 900)
        obj = harness.obj

        def boom(*args, **kwargs):
            raise RuntimeError("compactor exploded")

        real_compact = self.module.compact
        self.module.compact = boom
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.compact = real_compact

        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.stops, 0)
        self.assertEqual(obj.launches, [])
        self.assertEqual(obj.session_id, SESSION)
        self.assertIn("offline-compact:failed", obj.guard.names())
        # no waiting branch: the failure is final
        self.assertNotIn("injection-attempted", obj.guard.names())
        self.assertNotIn("compaction-requested", obj.guard.names())

    # -- a session already under the ceiling never spends a paid /compact ---

    def test_deterministic_session_under_ceiling_never_spends_paid_compact(self):
        harness = self.harness(mode="deterministic", usage_limit_until=None)
        obj = harness.obj
        # A small transcript: nothing needs eliding, so the pass must not hand
        # a paid /compact a turn just because the gate fired.
        self.assertTrue(obj.transcript_path.write_text(
            "\n".join(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "11111111-1111-4111-8111-111111111111",
                        "parentUuid": None,
                        "sessionId": SESSION,
                        "timestamp": "2026-11-18T09:00:00Z",
                        "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                    }
                )
                for _ in range(3)
            )
            + "\n"
        ))
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(read_written(harness.read_fd), b"")
        # Round 13 (R-0070, Telegram 11456): an under-ceiling session is a
        # SUCCESS with nothing to do -- one not-needed event, never a failed
        # or refused event, no 60 s refusal recheck, no stall alarm, and the
        # transcript copy is deleted.
        self.assertTrue(obj.guard.find("offline-compact:not-needed"), obj.guard.events)
        self.assertEqual(obj.guard.find("offline-compact:failed"), [])
        self.assertEqual(obj.guard.find("offline-compact:refused"), [])
        self.assertIsNone(obj.offline_stall_due_at)
        self.assertEqual(getattr(obj, "offline_refusal_recheck_count", 0), 0)
        self.assertFalse(
            [f for f in obj.guard.find("rearmed") if str(f.get("reason", "")).startswith("offline-compact-recheck:")],
            obj.guard.events,
        )
        self.assertEqual(harness.installed_sessions(), [])
        runs = Path(obj.offline_compact_root) / obj.channel
        leftovers = [d for d in runs.iterdir() if d.is_dir() and (d / "source.jsonl").exists()] if runs.exists() else []
        self.assertEqual(leftovers, [], "an under-ceiling run must leave no transcript copy behind")

    # -- 6. the ceiling trims the keep-set and the report shows both sizes -

    def test_ceiling_trims_keep_set_and_reports_both_sizes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            rows = build_transcript(source, big=9, tail=6, tool_chars=100_000)
            out = root / "out.jsonl"
            scores = {"r0-0": 0.99}
            for position in range(1, 9):
                scores["r%d-0" % position] = 0.01
            ranker = StubRanker(scores, self.module)

            result = self.module.compact(
                source,
                out,
                root / "archive",
                keep_recent_records=6,
                stub_over_chars=400,
                ceiling_tokens=70_000,
                chars_per_token=4.0,
                ranker=ranker,
            )

            self.assertTrue(result.ok, result.reason)
            report = result.report
            self.assertGreater(report["est_tokens_before"], 70_000)
            self.assertLessEqual(report["est_tokens_after"], 70_000)
            self.assertEqual(report["ceiling_tokens"], 70_000)
            self.assertTrue(report["ceiling_met"])
            self.assertEqual(report["tokenizer"], "chars/4")
            self.assertEqual(report["chars_per_token"], 4.0)
            self.assertIn("no provider tokenizer", report["token_estimate_basis"])
            self.assertEqual(report["selector"], "decider:stub")

            compacted = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
            kept = compacted[0]["message"]["content"][0]["content"]
            self.assertIsInstance(kept, str)
            self.assertLessEqual(len(kept), len(rows[0]["message"]["content"][0]["content"]))
            elided = compacted[1]["message"]["content"][0]["content"]
            # R-0032 restated this pin: an elided block is a POINTER into the
            # retained transcript (path, line, char count), not a bare stub.
            self.assertIn("elided", elided)
            self.assertIn("line 2 of", elided)
            self.assertIn(str(source), elided)
            self.assertIn("{:,}".format(len(rows[1]["message"]["content"][0]["content"])), elided)
            self.assertLess(len(elided), 400)
            self.assertGreater(report["elided_blocks"], 1)
            # The fitted fixed overhead can force the maximal fold; every
            # eligible old block may therefore be represented by a pointer.
            self.assertGreaterEqual(report["kept_verbatim"], 0)
            self.assertEqual(report["pointer_stubs"], report["elided_blocks"])
            self.assertEqual(report["pointers_verified"], report["pointer_stubs"])
            self.assertEqual(report["pointer_mismatch_count"], 0)

    def test_ceiling_that_cannot_be_met_refuses_to_ship(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            # Nothing is elidable at all: human text is never folded with
            # fold_prose off, and the tool output sits below stub_over_chars, so
            # the result is NOT smaller than the source and the pass refuses.
            # (A big cut that stays over the ceiling installs instead -- see
            # test_big_per_block_cut_without_range_fold_installs_and_alarms,
            # round 10 F2 / R-0069.)
            build_transcript(source, big=12, tail=0, tool_chars=100, human_chars=40_000)
            result = self.module.compact(
                source, root / "out.jsonl", root / "archive", keep_recent_records=0
            )
            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "ceiling-not-met")
            self.assertGreater(result.report["est_tokens_after"], 70_000)
            self.assertFalse(result.report["ceiling_met"])
            self.assertIsNone(result.out_path)

    # -- 6a. round 8: a large cut always installs and alarms over-ceiling ----

    def test_tail_exceeds_ceiling_installs_anyway_and_alarms_once(self):
        """Telegram 11246: the converging fold cut as deep as it could, the
        recent tail alone still exceeds the ceiling -- the smallest result
        installs anyway and claude-warm raises ONE offline-compact:over-ceiling
        OPERATOR_ALERT instead of refusing."""
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        # 40 old records of short tool output (below STUB_OVER_CHARS=150, so
        # the per-block pass elides nothing) plus a 30-record tail whose 80k-char
        # notes alone blow the 70k ceiling even after the tail shrinks to 4.
        rows = []
        previous = None
        for index in range(70):
            uid = str(uuid.uuid4())
            role = "user" if index % 2 == 0 else "assistant"
            if index < 40:
                content = [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_%d" % index,
                        "content": "out %d " % index + "x" * 100,
                    }
                ]
            else:
                content = [{"type": "text", "text": "huge tail %d " % index + "t" * 80_000}]
            rows.append(
                {
                    "type": role,
                    "uuid": uid,
                    "parentUuid": previous,
                    "sessionId": SESSION,
                    "timestamp": "2026-11-29T09:%02d:00Z" % index,
                    "message": {"role": role, "content": content},
                }
            )
            previous = uid
        harness.transcript.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        harness.rows = rows
        self.assertTrue(obj.attempt(command="/compact", purpose="compact"))
        installed = harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        report = json.loads(
            next(
                iter(Path(obj.offline_compact_root).glob("*/*/archive/compaction-report.json"))
            ).read_text()
        )
        self.assertGreater(report["range_folds"], 0)
        self.assertFalse(report["ceiling_met"])
        self.assertEqual(report["ceiling_reason"], "tail-exceeds-ceiling")
        self.assertEqual(report["tail_records_final"], 4)
        self.assertGreater(report["total_reload_tokens"], report["ceiling_tokens"])
        # exactly one over-ceiling alarm event, and it is an OPERATOR_ALERT event
        alarms = obj.guard.find("offline-compact:over-ceiling")
        self.assertEqual(len(alarms), 1, obj.guard.names())
        self.assertEqual(alarms[0]["reason"], "tail-exceeds-ceiling")
        self.assertIn("offline-compact:over-ceiling", self.warm.OPERATOR_ALERT_EVENTS)
        # the old refusal did NOT fire for this outcome
        self.assertNotIn(
            "ceiling-not-met", [f.get("reason") for f in obj.guard.find("offline-compact:failed")]
        )

    def test_big_per_block_cut_without_range_fold_installs_and_alarms(self):
        """Round 10 (F2): fold_prose=0 means no range fold runs, but a large
        per-block cut (tool output over STUB_OVER_CHARS) that still leaves the
        reload over the ceiling INSTALLS anyway and raises exactly ONE
        offline-compact:over-ceiling OPERATOR_ALERT -- a big cut never refuses
        (R-0069)."""
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        # 40 old records of 5k-char tool output (per-block elidable) plus a
        # 30-record tail whose 80k-char notes alone blow the 70k ceiling.
        rows = []
        previous = None
        for index in range(70):
            uid = str(uuid.uuid4())
            role = "user" if index % 2 == 0 else "assistant"
            if index < 40:
                content = [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_%d" % index,
                        "content": "out %d " % index + "x" * 5_000,
                    }
                ]
            else:
                content = [{"type": "text", "text": "huge tail %d " % index + "t" * 80_000}]
            rows.append(
                {
                    "type": role,
                    "uuid": uid,
                    "parentUuid": previous,
                    "sessionId": SESSION,
                    "timestamp": "2026-11-29T09:%02d:00Z" % index,
                    "message": {"role": role, "content": content},
                }
            )
            previous = uid
        harness.transcript.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        harness.rows = rows
        saved_fold = self.warm.OFFLINE_COMPACT_FOLD_PROSE
        self.warm.OFFLINE_COMPACT_FOLD_PROSE = 0
        try:
            self.assertTrue(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.warm.OFFLINE_COMPACT_FOLD_PROSE = saved_fold
        self.assertEqual(read_written(harness.read_fd), b"")
        installed = harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        report = self.relocation_report(obj)
        # no range fold ran (fold_prose=0), but the per-block pass cut a lot
        self.assertEqual(report["range_folds"], 0)
        self.assertFalse(report["fold_prose"])
        self.assertGreater(report["elided_blocks"], 0)
        self.assertLess(report["text_chars_after"], report["text_chars_before"])
        self.assertFalse(report["ceiling_met"])
        self.assertEqual(report["ceiling_reason"], "tail-exceeds-ceiling")
        self.assertGreater(report["total_reload_tokens"], report["ceiling_tokens"])
        # exactly one over-ceiling alarm event, and it is an OPERATOR_ALERT event
        alarms = obj.guard.find("offline-compact:over-ceiling")
        self.assertEqual(len(alarms), 1, obj.guard.names())
        self.assertEqual(alarms[0]["reason"], "tail-exceeds-ceiling")
        self.assertIn("offline-compact:over-ceiling", self.warm.OPERATOR_ALERT_EVENTS)
        self.assertNotIn(
            "ceiling-not-met", [f.get("reason") for f in obj.guard.find("offline-compact:failed")]
        )

    # -- 7. Decider unavailable -> deterministic fallback, labelled -------

    def test_decider_unavailable_runs_deterministic_fallback_labelled(self):
        # Port 9 on loopback refuses instantly: no network, no live endpoint.
        ranker = self.module.DeciderRanker(
            honey_url="http://127.0.0.1:9/decide", kikin_url=None, budget_ms=300
        )
        outcome = ranker.rank(
            [
                self.module.Candidate(
                    key="r0-0", position=0, block_index=0, chars=5000, uuid="u", excerpt="x"
                )
            ]
        )
        self.assertIn(outcome.selector, {"fallback:decider-unavailable", "fallback:decider-timeout"})
        self.assertFalse(outcome.usable)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            build_transcript(source, big=4, tail=2, tool_chars=90_000)
            result = self.module.compact(
                source, root / "out.jsonl", root / "archive", keep_recent_records=2, ranker=ranker
            )
            self.assertTrue(result.ok, result.reason)
            self.assertTrue(result.report["selector"].startswith("fallback:decider-"))
            self.assertNotEqual(result.report["decider_status"], "ok")

    def test_supervisor_logs_the_fallback_selector(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        previous = {key: os.environ.get(key) for key in (
            "CLAUDE_IDLE_COMPACT_DECIDER",
            "CLAUDE_IDLE_COMPACT_HONEY_DECIDER_URL",
            "CLAUDE_IDLE_COMPACT_KIKIN_DECIDER_URL",
            "SO_APPROVAL_HONEY_DECIDER_URL",
            "SO_APPROVAL_KIKIN_DECIDER_URL",
            "CLAUDE_IDLE_COMPACT_DECIDER_BUDGET_MS",
        )}
        os.environ["CLAUDE_IDLE_COMPACT_DECIDER"] = "auto"
        os.environ["CLAUDE_IDLE_COMPACT_HONEY_DECIDER_URL"] = "http://127.0.0.1:9/decide"
        os.environ["CLAUDE_IDLE_COMPACT_KIKIN_DECIDER_URL"] = ""
        os.environ.pop("SO_APPROVAL_HONEY_DECIDER_URL", None)
        os.environ.pop("SO_APPROVAL_KIKIN_DECIDER_URL", None)
        os.environ["CLAUDE_IDLE_COMPACT_DECIDER_BUDGET_MS"] = "300"
        try:
            self.assertTrue(obj.attempt(command="/compact", purpose="compact"))
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        compacted = obj.guard.find("offline-compact:compacted")
        self.assertTrue(compacted)
        self.assertTrue(str(compacted[-1]["selector"]).startswith("fallback:"), compacted[-1])
        self.assertIn("offline-compact:copy", obj.guard.names())

    # -- 8. nothing is dropped before its index entry exists --------------

    def test_nothing_is_dropped_before_its_index_entry_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            build_transcript(source, big=4, tail=2, tool_chars=90_000)
            out = root / "out.jsonl"
            index_db = root / "archive" / "index" / "elided.sqlite3"
            seen: list[str] = []

            def on_indexed(key: str, text: str) -> None:
                seen.append(key)
                connection = sqlite3.connect(str(index_db))
                try:
                    rows = connection.execute(
                        "SELECT chars FROM elided WHERE key = ?", (key,)
                    ).fetchall()
                    hits = [
                        row[0]
                        for row in connection.execute(
                            "SELECT key FROM elided WHERE elided MATCH ?", ("output",)
                        )
                    ]
                finally:
                    connection.close()
                self.assertTrue(rows, "the index row must be committed before the block is elided")
                self.assertEqual(rows[0][0], len(text))
                self.assertIn(key, hits, "the archived body must already be searchable")
                written = out.read_text() if out.exists() else ""
                # R-0032: the replacement is a pointer, so the absence to prove is
                # that no pointer for THIS record has been written yet.
                promised = "at line %d of" % (int(key[1:].split("-")[0]) + 1)
                self.assertNotIn(
                    promised, written, "no pointer may be written before its index row"
                )

            result = self.module.compact(
                source,
                out,
                root / "archive",
                keep_recent_records=2,
                stub_over_chars=400,
                ceiling_tokens=10_000,
                on_indexed=on_indexed,
            )
            self.assertTrue(result.ok, result.reason)
            self.assertEqual(len(seen), result.report["elided_blocks"])
            self.assertTrue(result.report["index_entries"] == len(seen))

    def test_index_failure_drops_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            build_transcript(source, big=4, tail=2, tool_chars=90_000)
            out = root / "out.jsonl"
            real_add = self.module.ElisionIndex.add
            calls = {"n": 0}

            def flaky(index, key, body, line=None):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise sqlite3.OperationalError("disk I/O error")
                return real_add(index, key, body, line)

            self.module.ElisionIndex.add = flaky
            try:
                result = self.module.compact(
                    source,
                    out,
                    root / "archive",
                    keep_recent_records=2,
                    stub_over_chars=400,
                    ceiling_tokens=10_000,
                )
            finally:
                self.module.ElisionIndex.add = real_add

            self.assertFalse(result.ok)
            self.assertEqual(result.reason, "index-or-write-failed")
            self.assertFalse(out.exists(), "a partial compacted copy must not survive")

    # -- the relaunch really goes through pty.fork + os.execvpe -----------

    def test_relaunch_execs_the_new_session_under_a_faked_pty(self):
        harness = self.harness(mode="deterministic")
        obj = harness.obj
        obj.session_override = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        obj.executable = "/usr/bin/claude"
        obj.session_dir = Path(obj.offline_compact_root)
        obj.socket_path = obj.session_dir / "control.sock"
        obj.watched_servers = ()
        obj.development_channel_opt_ins = ()
        obj.development_channel_accept_deadline = None
        obj.command_deadline = None
        obj._install_signals = lambda: None
        obj._install_terminal = lambda: None
        obj._register_herdr = lambda: None
        obj.herdr = type("Herdr", (), {"child_pid": None})()
        obj._write_state = lambda: None
        obj.selector = FakeSelector()
        obj.child_tty = None
        obj.child_tty_device = None

        recorded = {}

        def fake_fork():
            return 0, harness.write_fd

        def fake_exec(executable, argv, environment):
            recorded["argv"] = argv
            recorded["environment"] = dict(environment)
            raise SystemExit(0)

        real_fork, real_exec = self.warm.pty.fork, self.warm.os.execvpe
        real_exit, real_set_blocking = self.warm.os._exit, self.warm.os.set_blocking
        self.warm.pty.fork = fake_fork
        self.warm.os.execvpe = fake_exec
        self.warm.os._exit = lambda code: None
        self.warm.os.set_blocking = lambda fd, value: None
        # an inherited native window var must NOT reach the child
        os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "800000"
        try:
            self.warm.Supervisor.launch(obj)
        finally:
            os.environ.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
            self.warm.pty.fork = real_fork
            self.warm.os.execvpe = real_exec
            self.warm.os._exit = real_exit
            self.warm.os.set_blocking = real_set_blocking

        argv = recorded["argv"]
        self.assertEqual(argv[0], "/usr/bin/claude")
        self.assertIn("--resume", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], obj.session_override)
        # native auto-compaction off in the child env, idle compaction off in argv
        environment = recorded["environment"]
        self.assertEqual(environment.get("DISABLE_AUTO_COMPACT"), "1")
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", environment)
        self.assertIn("--settings", argv)
        # Round 6 (D3a) and later: the relaunch carries every native
        # compaction key switched off, not idleCompaction alone.
        settings = json.loads(argv[argv.index("--settings") + 1])
        for key in ("idleCompaction", "autoCompactEnabled", "precomputeCompactionEnabled"):
            self.assertIs(settings.get(key), False, key)

    # -- argv rewriting ---------------------------------------------------

    def test_argv_with_session_rewrites_every_launcher_shape(self):
        new = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        self.assertEqual(
            self.warm.argv_with_session(["claude", "--resume", "old"], new),
            ["claude", "--resume", new],
        )
        self.assertEqual(
            self.warm.argv_with_session(["claude", "--resume=old"], new),
            ["claude", "--resume=" + new],
        )
        self.assertEqual(
            self.warm.argv_with_session(["claude", "--continue"], new),
            ["claude", "--resume", new],
        )
        self.assertEqual(
            self.warm.argv_with_session(["claude", "-c"], new),
            ["claude", "--resume", new],
        )
        self.assertEqual(
            self.warm.argv_with_session(["claude", "--model", "x"], new),
            ["--resume", new, "claude", "--model", "x"],
        )

    # -- policy parity with the landed standalone tool --------------------

    def test_stub_policy_matches_the_landed_compact_offline_tool(self):
        if not LANDED_TOOL.is_file():
            self.skipTest("compact_offline.py not present: %s" % LANDED_TOOL)
        landed = load_module(LANDED_TOOL, "landed_compact_offline")
        record = {
            "uuid": "u1",
            "parentUuid": None,
            "type": "user",
            "timestamp": "2026-11-18T09:00:00Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t", "content": "one\ntwo\n" + "z" * 900},
                    {"type": "text", "text": "human words"},
                ],
            },
        }
        self.assertEqual(self.module.STUB_TEMPLATE, landed.STUB_TEMPLATE)
        self.assertEqual(self.module.text_of_part(record["message"]["content"][0]),
                         landed.text_of_part(record["message"]["content"][0]))
        self.assertEqual(self.module.all_text(record), landed.all_text(record))
        self.assertEqual(self.module.human_text(record), landed.human_text(record))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            rows = build_transcript(source, big=3, tail=2, tool_chars=2_000)
            import contextlib
            import io

            with contextlib.redirect_stdout(io.StringIO()):
                code = landed.main(
                    [
                        "--source", str(source),
                        "--out", str(root / "landed.jsonl"),
                        "--archive", str(root / "landed-archive"),
                        "--keep-recent-records", "2",
                        "--stub-over-chars", "400",
                    ]
                )
            self.assertEqual(code, 0)
            ours = self.module.compact(
                source,
                root / "ours.jsonl",
                root / "our-archive",
                keep_recent_records=2,
                stub_over_chars=400,
                ceiling_tokens=1_000,
            )
            self.assertTrue(ours.ok, ours.reason)
            self.assertGreater(ours.report["elided_blocks"], 0)
            landed_rows = [
                json.loads(line)
                for line in (root / "landed.jsonl").read_text().splitlines()
                if line.strip()
            ]
            our_rows = [
                json.loads(line)
                for line in (root / "ours.jsonl").read_text().splitlines()
                if line.strip()
            ]
            self.assertEqual(len(landed_rows), len(our_rows))
            # Same stub policy, same key, same text: the landed tool stubs every
            # block over the limit, this engine stubs only as many as the ceiling
            # needs, so every block we elided must match the landed output byte
            # for byte and every block we kept must be one the tool would have cut.
            for position, (left, right) in enumerate(zip(landed_rows, our_rows)):
                landed_block = left["message"]["content"][0]
                our_block = right["message"]["content"][0]
                if not (isinstance(landed_block, dict) and "tool_use_id" in landed_block):
                    # a text record in the protected tail: identical, untouched
                    self.assertEqual(landed_block, our_block)
                    continue
                if "tool output elided" in our_block["content"]:
                    self.assertEqual(landed_block["content"], our_block["content"])
                else:
                    self.assertIn("tool output elided", landed_block["content"])
            self.assertEqual(
                [row["uuid"] for row in landed_rows], [row["uuid"] for row in rows]
            )


    # -- 9. R-0032: the COLD BOUNDARY is the trigger, not the token count -----

    def test_due_rule_reads_the_cache_not_the_transcript_size(self):
        due = self.warm.offline_compact_due
        self.assertEqual(
            due(status="idle", idle_age=10, cache_idle_seconds=3300, usage_limited=False),
            (False, "cache-warm"),
        )
        self.assertEqual(
            due(status="idle", idle_age=4000, cache_idle_seconds=3300, usage_limited=False),
            (True, "cache-cold"),
        )
        self.assertEqual(
            due(status="active", idle_age=4000, cache_idle_seconds=3300, usage_limited=False),
            (False, "seat-active"),
        )
        self.assertEqual(
            due(status="idle", idle_age=1, cache_idle_seconds=3300, usage_limited=True),
            (True, "usage-limited"),
        )
        self.assertEqual(
            due(status="active", idle_age=None, cache_idle_seconds=None, usage_limited=True),
            (False, "seat-active"),
        )
        self.assertEqual(
            due(status="idle", idle_age=None, cache_idle_seconds=None, usage_limited=False),
            (True, "cache-unmeasured"),
        )

    def test_warm_cache_and_idle_seat_do_not_run_the_pass(self):
        """A 900K-token session at a warm cache is the NORMAL state: do nothing."""
        harness = self.harness(mode="deterministic", tokens=900_000)
        obj = harness.obj
        obj.cache_idle_seconds = 3300  # 55 minutes of cache left
        obj.last_normal_stop = time.time() - 10  # inside the disposable60s main-idle window

        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))

        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(harness.stops, 0)
        self.assertEqual(obj.launches, [])
        trigger = obj.guard.find("offline-compact:trigger")[-1]
        self.assertFalse(trigger["due"])
        self.assertEqual(trigger["trigger"], "cache-warm")
        not_due = obj.guard.find("offline-compact:not-due")
        self.assertTrue(not_due, obj.guard.events)
        self.assertEqual(not_due[-1]["reason"], "cache-warm")
        # correct behaviour, never a failure and never a gate refusal
        self.assertNotIn("offline-compact:failed", obj.guard.names())
        self.assertNotIn("offline-compact:refused", obj.guard.names())
        self.assertNotIn("injection-attempted", obj.guard.names())

    def test_active_seat_never_compacts_however_cold_the_cache_is(self):
        harness = self.harness(mode="deterministic", tokens=900_000)
        obj = harness.obj
        obj.status = "active"
        obj.cache_idle_seconds = 1  # unequivocally cold
        obj.last_normal_stop = time.time() - 100_000

        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))

        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        refused = obj.guard.find("offline-compact:refused")
        self.assertTrue(refused, obj.guard.events)
        self.assertEqual(refused[-1]["reason"], "session-active")

    def test_cold_cache_and_idle_seat_run_the_pass(self):
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.cache_idle_seconds = 60
        obj.last_normal_stop = time.time() - 300  # past the boundary

        self.assertTrue(obj.attempt(command="/compact", purpose="compact"))

        trigger = obj.guard.find("offline-compact:trigger")[-1]
        self.assertTrue(trigger["due"])
        self.assertEqual(trigger["trigger"], "cache-cold")
        self.assertEqual(len(harness.installed_sessions()), 1)

    def test_quota_cannot_invalidate_a_warm_main_cache(self):
        harness = self.harness(
            mode="deterministic", tokens=300_000, usage_limit_until=time.time() + 600
        )
        obj = harness.obj
        obj.cache_idle_seconds = 3300
        obj.last_normal_stop = time.time() - 30  # WARM: the paid path is blocked

        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))

        trigger = obj.guard.find("offline-compact:trigger")[-1]
        self.assertEqual(trigger["trigger"], "cache-warm")
        self.assertFalse(trigger["due"])
        self.assertEqual(harness.installed_sessions(), [])

    def test_verified_small_input_satisfies_idle_check_without_rewriting(self):
        harness = self.harness(
            mode="deterministic", tokens=1_000, usage_limit_until=time.time() + 600
        )
        obj = harness.obj
        obj.cache_idle_seconds = 1
        obj.last_normal_stop = time.time() - 3_600

        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))

        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(obj.guard.find("offline-compact:refused"), [])
        self.assertEqual(obj.last_state_transition, "offline-compact:not-needed")
        self.assertFalse(obj._idle_compaction_pending())
        # Fresh measured small input is successful, so no periodic retry/fence.
        self.assertEqual(obj.guard.find("offline-compact:trigger"), [])

    # -- Capacity trigger: actual window required; legacy absolute knobs ignored ---------

    def test_warm_veto_does_not_permanently_latch_engine_running(self):
        harness=self.harness(mode="deterministic",tokens=300000)
        owner=harness.obj;owner.cache_idle_seconds=3300;owner.last_normal_stop=time.time()-10
        self.assertFalse(owner.attempt())
        self.assertIsNone(owner.offline_compact_stage)
        owner.last_normal_stop=time.time()-4000
        self.assertTrue(owner.attempt())
        self.assertEqual(len(harness.installed_sessions()),1)

    def test_size_trigger_unset_leaves_a_warm_cache_not_due(self):
        saved = os.environ.pop("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS", None)
        try:
            due = self.warm.offline_compact_due
            self.assertEqual(
                due(
                    status="idle",
                    idle_age=10,
                    cache_idle_seconds=3300,
                    usage_limited=False,
                    current_tokens=900_000,
                ),
                (False, "cache-warm"),
            )
            os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = "0"
            self.assertEqual(
                due(
                    status="idle",
                    idle_age=10,
                    cache_idle_seconds=3300,
                    usage_limited=False,
                    current_tokens=900_000,
                ),
                (False, "cache-warm"),
            )
        finally:
            os.environ.pop("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS", None)
            if saved is not None:
                os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = saved

    def test_size_trigger_exceeded_makes_a_warm_cache_due_with_size_trigger_reason(self):
        saved = os.environ.get("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS")
        os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = "500000"
        try:
            due = self.warm.offline_compact_due
            self.assertEqual(
                due(
                    status="idle",
                    idle_age=10,
                    cache_idle_seconds=3300,
                    usage_limited=False,
                    context_window_tokens=625_000,
                    current_tokens=600_000,
                ),
                (True, "size-trigger"),
            )
            # at or above: exactly at the 85% trigger (531,250 of 625,000) is due
            self.assertEqual(
                due(
                    status="idle",
                    idle_age=10,
                    cache_idle_seconds=3300,
                    usage_limited=False,
                    context_window_tokens=625_000,
                    current_tokens=531_250,
                ),
                (True, "size-trigger"),
            )
            # below the trigger: warm cache stays not-due
            self.assertEqual(
                due(
                    status="idle",
                    idle_age=10,
                    cache_idle_seconds=3300,
                    usage_limited=False,
                    context_window_tokens=625_000,
                    current_tokens=531_249,
                ),
                (False, "cache-warm"),
            )
            # an active seat is never size-triggered
            self.assertEqual(
                due(
                    status="active",
                    idle_age=10,
                    cache_idle_seconds=3300,
                    usage_limited=False,
                    context_window_tokens=625_000,
                    current_tokens=600_000,
                ),
                (False, "seat-active"),
            )
        finally:
            os.environ.pop("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS", None)
            if saved is not None:
                os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = saved

    def test_measured_capacity_pressure_at_stop_precedes_the_warm_cache_wait(self):
        """20 Dec recovery: warm cache cannot postpone a finite context limit."""
        saved = os.environ.get("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS")
        os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = "500000"
        try:
            harness = self.harness(mode="deterministic", tokens=531_250)
            obj = harness.obj
            obj.current_context_window_tokens = 625_000
            obj.cache_idle_seconds = 3300  # warm
            obj.last_normal_stop = time.time() - 10
            self.assertTrue(obj.attempt(command="/compact", purpose="compact"))
            trigger = obj.guard.find("offline-compact:trigger")[-1]
            self.assertTrue(trigger["due"])
            self.assertEqual(trigger["trigger"], "size-trigger")
            self.assertEqual(len(harness.installed_sessions()), 1)
            self.assertEqual(read_written(harness.read_fd), b"")
            # the same warm cache stays not-due exactly one token below 85%
            self.assertEqual(
                self.warm.offline_compact_due(
                    status="idle", idle_age=10, cache_idle_seconds=3300,
                    usage_limited=False, context_window_tokens=625_000,
                    current_tokens=531_249),
                (False, "cache-warm"))
        finally:
            os.environ.pop("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS", None)
            if saved is not None:
                os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = saved

    def test_size_trigger_off_keeps_the_warm_cache_not_due(self):
        """An unknown window stays unknown even when the old absolute knob is set."""
        saved = os.environ.pop("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS", None)
        try:
            harness = self.harness(mode="deterministic", tokens=900_000)
            obj = harness.obj
            obj.cache_idle_seconds = 3300
            obj.last_normal_stop = time.time() - 10
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
            trigger = obj.guard.find("offline-compact:trigger")[-1]
            self.assertFalse(trigger["due"])
            self.assertEqual(trigger["trigger"], "cache-warm")
            self.assertEqual(harness.installed_sessions(), [])
        finally:
            if saved is not None:
                os.environ["CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS"] = saved

    # -- D4a: bounded retries of a failed deterministic pass -------------------

    def _failing_harness(self, **kwargs):
        """A harness whose deterministic pass always fails (compactor error)."""
        harness = self.harness(mode="deterministic", **kwargs)
        real_compact = self.module.compact

        def boom(*args, **kw):
            raise RuntimeError("compactor exploded")

        self.module.compact = boom
        self.addCleanup(setattr, self.module, "compact", real_compact)
        return harness

    def test_a_failed_pass_schedules_at_most_two_bounded_retries(self):
        harness = self._failing_harness()
        obj = harness.obj
        # first failure: retry 1 armed after 60 s
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(obj.offline_compact_retry_count, 1)
        self.assertEqual(obj.timer_kind, "compact")
        first_deadline = obj.timer_deadline
        self.assertIsNotNone(first_deadline)
        self.assertLessEqual(first_deadline - time.time(), 60.0 + 5)
        self.assertGreater(first_deadline - time.time(), 30.0)
        # the run loop consumes the timer and fires it: attempt() again, and the
        # retry still goes through the deterministic pass only
        obj.timer_deadline = None
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(obj.offline_compact_retry_count, 2)
        second_deadline = obj.timer_deadline
        self.assertIsNotNone(second_deadline)
        self.assertEqual(obj.timer_kind, "compact")
        self.assertLessEqual(second_deadline - time.time(), 600.0 + 5)
        self.assertGreater(second_deadline - time.time(), 300.0)
        # third failure: NO further retry (never more than 2 per Stop)
        obj.timer_deadline = None
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertIsNone(obj.timer_deadline)
        self.assertEqual(obj.offline_compact_retry_count, 2)
        # every failure still logged offline-compact:failed (the alarm)
        failures = obj.guard.find("offline-compact:failed")
        self.assertEqual(len(failures), 3)
        self.assertIn("offline-compact:failed", self.warm.OPERATOR_ALERT_EVENTS)
        # and nothing was ever injected into the PTY
        self.assertEqual(read_written(harness.read_fd), b"")
        retries = [
            f["reason"] for e, f in obj.guard.events
            if e == "rearmed" and str(f.get("reason", "")).startswith("offline-compact-retry")
        ]
        self.assertEqual(retries, ["offline-compact-retry:1", "offline-compact-retry:2"])

    def test_a_new_stop_resets_the_retry_count(self):
        harness = self._failing_harness()
        obj = harness.obj
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        obj.timer_deadline = None
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        obj.timer_deadline = None
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertIsNone(obj.timer_deadline)
        self.assertEqual(obj.offline_compact_retry_count, 2)  # ceiling reached
        # a new normal Stop resets the budget
        reply = obj._handle_event(
            {
                "kind": "event",
                "channel": obj.channel,
                "event": "stop",
                "session_id": obj.session_id,
                "stop_hook_active": False,
            }
        )
        self.assertTrue(reply.get("ok"))
        self.assertEqual(obj.offline_compact_retry_count, 0)
        # the next failure arms a fresh first retry again (cache made cold)
        obj.transcript_quiescence_deadline = None
        obj.last_normal_stop = time.time() - 300
        obj.last_lifecycle_activity = time.time() - 300
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(obj.offline_compact_retry_count, 1)
        self.assertIsNotNone(obj.timer_deadline)
        self.assertEqual(obj.timer_kind, "compact")


    # -- D3c: settings env blocks that re-enable a native knob ---------------

    def test_native_compaction_env_conflicts_are_named_by_file_and_key_only(self):
        mod = self.warm._compaction_settings_module()
        self.assertIsNotNone(mod)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            cwd = root / "cwd"
            (home / ".claude").mkdir(parents=True)
            (cwd / ".claude").mkdir(parents=True)
            # pin the managed-settings path so the test never reads the host's
            saved_managed = os.environ.get(mod.MANAGED_SETTINGS_ENV)
            os.environ[mod.MANAGED_SETTINGS_ENV] = str(root / "no-managed-settings.json")
            (home / ".claude" / "settings.json").write_text(
                json.dumps({"env": {"DISABLE_AUTO_COMPACT": "0", "OTHER": "x"}})
            )
            (cwd / ".claude" / "settings.local.json").write_text(
                json.dumps({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}})
            )
            settings_file = root / "seat.json"
            settings_file.write_text(
                json.dumps({"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50", "KEEP": "1"}})
            )
            saved_home = os.environ.get(mod.HOME_OVERRIDE_ENV)
            saved_cwd = os.environ.get(mod.CWD_OVERRIDE_ENV)
            os.environ[mod.HOME_OVERRIDE_ENV] = str(home)
            os.environ[mod.CWD_OVERRIDE_ENV] = str(cwd)
            try:
                conflicts = mod.env_conflicts(
                    ["claude", "--settings", str(settings_file), "--resume", SESSION]
                )
            finally:
                for var, saved in ((mod.HOME_OVERRIDE_ENV, saved_home), (mod.CWD_OVERRIDE_ENV, saved_cwd),
                                   (mod.MANAGED_SETTINGS_ENV, saved_managed)):
                    if saved is None:
                        os.environ.pop(var, None)
                    else:
                        os.environ[var] = saved
            by_key = {c["key"]: c["file"] for c in conflicts}
            self.assertEqual(
                set(by_key),
                {
                    "DISABLE_AUTO_COMPACT",
                    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
                    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
                },
            )
            self.assertIn("settings.json", by_key["DISABLE_AUTO_COMPACT"])
            self.assertIn("settings.local.json", by_key["CLAUDE_CODE_AUTO_COMPACT_WINDOW"])
            self.assertEqual(by_key["CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"], str(settings_file))
            # values are never reported -- only file and key
            for item in conflicts:
                self.assertEqual(set(item), {"file", "key"})

    def test_a_compliant_env_block_raises_no_conflict_and_the_supervisor_logs_it(self):
        mod = self.warm._compaction_settings_module()
        self.assertIn("native-compaction-env-conflict", self.warm.OPERATOR_ALERT_EVENTS)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            cwd = root / "cwd"
            (home / ".claude").mkdir(parents=True)
            (cwd / ".claude").mkdir(parents=True)
            # pin the managed-settings path so the test never reads the host's
            saved_managed = os.environ.get(mod.MANAGED_SETTINGS_ENV)
            os.environ[mod.MANAGED_SETTINGS_ENV] = str(root / "no-managed-settings.json")
            (home / ".claude" / "settings.json").write_text(
                json.dumps({"env": {"DISABLE_AUTO_COMPACT": "1", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1"}})
            )
            (cwd / ".claude" / "settings.json").write_text(json.dumps({"env": {"UNRELATED": "yes"}}))
            saved = (os.environ.get(mod.HOME_OVERRIDE_ENV), os.environ.get(mod.CWD_OVERRIDE_ENV))
            os.environ[mod.HOME_OVERRIDE_ENV] = str(home)
            os.environ[mod.CWD_OVERRIDE_ENV] = str(cwd)
            try:
                self.assertEqual(mod.env_conflicts(["claude", "--resume", SESSION]), [])
                # and through the supervisor hook the event is logged per conflict
                harness = self.harness(mode="deterministic")
                obj = harness.obj
                (home / ".claude" / "settings.local.json").write_text(
                    json.dumps({"env": {"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "80"}})
                )
                mod.log_env_conflicts(obj, obj.argv)
                events = obj.guard.find("native-compaction-env-conflict")
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["key"], "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE")
                self.assertIn("settings.local.json", events[0]["file"])
                self.assertNotIn("80", json.dumps(events[0]))
            finally:
                for var, value in zip(
                    (mod.HOME_OVERRIDE_ENV, mod.CWD_OVERRIDE_ENV, mod.MANAGED_SETTINGS_ENV),
                    (*saved, saved_managed),
                ):
                    if value is None:
                        os.environ.pop(var, None)
                    else:
                        os.environ[var] = value

    def test_managed_settings_file_is_scanned_and_the_path_is_overridable(self):
        """D3c round 5 nit: /etc/claude-code/managed-settings.json (the highest
        precedence) is scanned for env conflicts too, and the path is
        overridable for tests (env var and keyword)."""
        mod = self.warm._compaction_settings_module()
        self.assertEqual(str(mod.DEFAULT_MANAGED_SETTINGS), "/etc/claude-code/managed-settings.json")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            cwd = root / "cwd"
            (home / ".claude").mkdir(parents=True)
            (cwd / ".claude").mkdir(parents=True)
            managed = root / "managed-settings.json"
            managed.write_text(json.dumps({"env": {"DISABLE_AUTO_COMPACT": "0"}}), encoding="utf-8")
            saved = (
                os.environ.get(mod.HOME_OVERRIDE_ENV),
                os.environ.get(mod.CWD_OVERRIDE_ENV),
                os.environ.get(mod.MANAGED_SETTINGS_ENV),
            )
            os.environ[mod.HOME_OVERRIDE_ENV] = str(home)
            os.environ[mod.CWD_OVERRIDE_ENV] = str(cwd)
            os.environ[mod.MANAGED_SETTINGS_ENV] = str(managed)
            try:
                conflicts = mod.env_conflicts(["claude", "--resume", SESSION])
                self.assertEqual(
                    conflicts, [{"file": str(managed), "key": "DISABLE_AUTO_COMPACT"}]
                )
                # the managed= keyword overrides the environment
                other = root / "other-managed.json"
                other.write_text(
                    json.dumps({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000"}}), encoding="utf-8"
                )
                conflicts = mod.env_conflicts(["claude", "--resume", SESSION], managed=other)
                self.assertEqual(
                    conflicts, [{"file": str(other), "key": "CLAUDE_CODE_AUTO_COMPACT_WINDOW"}]
                )
                # settings_sources lists the managed file first
                labels = [label for label, _data in mod.settings_sources(["claude", "--resume", SESSION])]
                self.assertEqual(labels[0], str(managed))
            finally:
                for var, value in zip(
                    (mod.HOME_OVERRIDE_ENV, mod.CWD_OVERRIDE_ENV, mod.MANAGED_SETTINGS_ENV), saved
                ):
                    if value is None:
                        os.environ.pop(var, None)
                    else:
                        os.environ[var] = value

    # -- 10. R-0032: an elided block becomes a LINE-NUMBER POINTER ------------

    def test_pointer_stub_names_the_source_line_and_char_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "90035468-c967-4a1b-8a2e-0123456789ab.jsonl"
            rows = build_transcript(source, big=4, tail=1, tool_chars=90_000)
            out = root / "out.jsonl"
            result = self.module.compact(
                source, out, root / "archive", keep_recent_records=1, ceiling_tokens=10_000
            )
            self.assertTrue(result.ok, result.reason)
            compacted = [
                json.loads(line) for line in out.read_text().splitlines() if line.strip()
            ]
            pointers = 0
            for index, record in enumerate(compacted):
                part = record["message"]["content"][0]
                if "elided" not in str(part.get("content")):
                    continue
                pointers += 1
                original = rows[index]["message"]["content"][0]["content"]
                self.assertEqual(
                    part["content"],
                    self.module.pointer_text(len(original), index + 1, str(source)),
                )
                self.assertIn(str(source), part["content"])
                self.assertIn("line %d of" % (index + 1), part["content"])
                self.assertIn("{:,} chars".format(len(original)), part["content"])
                self.assertLess(len(part["content"]), 400)
            self.assertGreater(pointers, 0)
            self.assertEqual(pointers, result.report["pointer_stubs"])

    def test_every_pointer_resolves_to_the_record_it_names(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            build_transcript(source, big=5, tail=1, tool_chars=90_000)
            result = self.module.compact(
                source,
                root / "out.jsonl",
                root / "archive",
                keep_recent_records=1,
                ceiling_tokens=10_000,
            )
            self.assertTrue(result.ok, result.reason)
            self.assertEqual(result.report["pointer_stubs"], result.report["elided_blocks"])
            self.assertEqual(
                result.report["pointers_verified"], result.report["pointer_stubs"]
            )
            self.assertEqual(result.report["pointer_mismatch_count"], 0)
            self.assertEqual(result.report["pointer_verification_basis"], "copy")

            # Independent re-check against the source file itself.
            lines = source.read_text().splitlines()
            compacted = [
                json.loads(line)
                for line in Path(result.report["out"]).read_text().splitlines()
                if line.strip()
            ]
            checked = 0
            for index, record in enumerate(compacted):
                part = record["message"]["content"][0]
                if "elided" not in str(part.get("content")):
                    continue
                match = re.search(r"at line (\d+) of", part["content"])
                self.assertIsNotNone(match)
                line_number = int(match.group(1))
                self.assertEqual(line_number, index + 1)
                named = json.loads(lines[line_number - 1])
                self.assertEqual(named["uuid"], record["uuid"])
                checked += 1
            self.assertGreater(checked, 0)
            self.assertEqual(checked, result.report["pointer_stubs"])

    def test_a_pointer_that_names_the_wrong_line_refuses_and_installs_nothing(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        real = self.module.pointer_text
        self.module.pointer_text = lambda chars, line, name: real(chars, line + 1, name)
        try:
            self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        finally:
            self.module.pointer_text = real

        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertEqual(harness.installed_sessions(), [])
        self.assertEqual(obj.session_id, SESSION)
        self.assertEqual(harness.stops, 0)
        self.assertEqual(obj.launches, [])
        self.assertEqual(
            list(Path(obj.offline_compact_root).glob("*/*/compacted.jsonl")), [],
            "a refused output must not be left behind",
        )
        failures = obj.guard.find("offline-compact:failed")
        self.assertTrue(failures, obj.guard.events)
        self.assertEqual(failures[-1]["reason"], "pointer-mismatch")
        compacted = obj.guard.find("offline-compact:compacted")[-1]
        self.assertGreater(compacted["pointer_mismatch_count"], 0)
        self.assertEqual(compacted["pointers_verified"], 0)

    # -- 11. the ceiling is a cold RELOAD total: harness + conversation --------

    def test_harness_resolver_counts_one_global_and_exactly_one_scope_file(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            (home / ".claude" / "CLAUDE.md").write_text("g" * 4_000)
            (home / "HelmCortex").mkdir()
            (home / "HelmCortex" / "CLAUDE.md").write_text("s" * 40_000)
            # Present on disk, and must NOT be summed in for the Claude family.
            (home / "HelmCortex" / "AGENTS.md").write_text("a" * 60_000)

            baseline = self.module.resolve_harness("claude", "helmcortex", home=home)
            self.assertEqual(baseline.source, "measured")
            self.assertEqual([item["role"] for item in baseline.files], ["global", "scope"])
            self.assertTrue(baseline.files[0]["path"].endswith(".claude/CLAUDE.md"))
            self.assertTrue(baseline.files[1]["path"].endswith("HelmCortex/CLAUDE.md"))
            self.assertEqual(baseline.chars, 44_000)
            self.assertEqual(baseline.tokens, 11_000)

            codex = self.module.resolve_harness("codex", "helmcortex", home=home)
            self.assertEqual([item["role"] for item in codex.files], ["global", "scope"])
            self.assertTrue(codex.files[1]["path"].endswith("HelmCortex/AGENTS.md"))
            self.assertEqual(codex.chars, 64_000)
            self.assertEqual(codex.tokens, 16_000)

    def test_harness_resolver_refuses_two_scope_files(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            (home / ".claude" / "CLAUDE.md").write_text("g" * 400)
            helm = home / "HelmCortex"
            dot = home / "DotCortex"
            helm.mkdir()
            dot.mkdir()
            (helm / "CLAUDE.md").write_text("h" * 400)
            (dot / "CLAUDE.md").write_text("d" * 400)

            with self.assertRaises(self.module.HarnessScopeError):
                self.module.resolve_harness(
                    "claude",
                    "helmcortex",
                    home=home,
                    scope_files=[helm / "CLAUDE.md", dot / "CLAUDE.md"],
                )
            with self.assertRaises(self.module.HarnessScopeError):
                self.module.resolve_harness("claude", "helmcortex", home=home, scope_files=[])
            # HelmCortex and DotCortex are never summed for one seat either.
            single = self.module.resolve_harness(
                "claude", "dotcortex", home=home, scope_files=[dot / "CLAUDE.md"]
            )
            self.assertEqual(single.chars, 800)
            self.assertEqual(len(single.files), 2)

    def test_hermes_harness_is_excluded_not_modelled(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / "HelmCortex").mkdir()
            (home / "HelmCortex" / "CLAUDE.md").write_text("x" * 400_000)
            baseline = self.module.resolve_harness("hermes", "helmcortex", home=home)
            self.assertEqual(baseline.tokens, 0)
            self.assertEqual(baseline.source, "excluded:hermes")
            self.assertEqual(baseline.files, [])

    def test_harness_falls_back_to_a_documented_estimate_and_says_so(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)  # no instruction files at all
            baseline = self.module.resolve_harness("claude", "helmcortex", home=home)
            self.assertEqual(baseline.source, "estimate:measurement-failed")
            self.assertEqual(baseline.tokens, self.module.DEFAULT_HARNESS_ESTIMATE_TOKENS)
            self.assertEqual(baseline.files, [])

    def test_harness_measurement_is_cached_per_seat_and_re_measured_on_change(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".claude").mkdir()
            (home / ".claude" / "CLAUDE.md").write_text("g" * 4_000)
            (home / "DotCortex").mkdir()
            scope = home / "DotCortex" / "CLAUDE.md"
            scope.write_text("s" * 8_000)
            cache = home / "state" / "harness-baseline.json"

            first = self.module.measure_harness(
                "claude", "dotcortex", home=home, cache_path=cache, seat="seat-a"
            )
            self.assertEqual((first.source, first.tokens), ("measured", 3_000))
            self.assertTrue(cache.is_file())

            cached = self.module.measure_harness(
                "claude", "dotcortex", home=home, cache_path=cache, seat="seat-a"
            )
            self.assertEqual((cached.source, cached.tokens), ("cache", 3_000))

            other_seat = self.module.measure_harness(
                "claude", "dotcortex", home=home, cache_path=cache, seat="seat-b"
            )
            self.assertEqual(other_seat.source, "measured")

            scope.write_text("s" * 12_000)  # the instruction file changed
            revised = self.module.measure_harness(
                "claude", "dotcortex", home=home, cache_path=cache, seat="seat-a"
            )
            self.assertEqual((revised.source, revised.tokens), ("measured", 4_000))

            override = self.module.measure_harness(
                "claude",
                "dotcortex",
                home=home,
                cache_path=cache,
                seat="seat-a",
                override_tokens=12_345,
            )
            self.assertEqual((override.source, override.tokens), ("override", 12_345))

    def test_harness_that_pushes_the_total_over_the_ceiling_refuses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            # 10 text records x 22_000 chars = 55K conversation tokens: inside the
            # 70K ceiling on its own, outside a 50K conversation budget.
            rows = []
            previous = None
            for index in range(10):
                uid = str(uuid.uuid4())
                rows.append(
                    {
                        "type": "user",
                        "uuid": uid,
                        "parentUuid": previous,
                        "sessionId": SESSION,
                        "timestamp": "2026-11-18T09:%02d:00Z" % index,
                        "message": {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "note %d " % index + "y" * 22_000}
                            ],
                        },
                    }
                )
                previous = uid
            source.write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
            )

            alone = self.module.compact(
                source, root / "alone.jsonl", root / "archive-alone", keep_recent_records=0
            )
            self.assertNotEqual(alone.reason, "no-elision-needed")
            self.assertFalse(alone.report["ceiling_met"])
            self.assertEqual(alone.report["harness_tokens"], 0)
            self.assertEqual(alone.report["conversation_budget_tokens"], 70_000)
            self.assertGreater(alone.report["total_reload_tokens"], 70_000)

            harness = {
                "harness_family": "claude",
                "harness_scope": "helmcortex",
                "harness_tokens": 20_000,
                "harness_source": "test",
                "harness_files": [],
            }
            pushed = self.module.compact(
                source,
                root / "pushed.jsonl",
                root / "archive-pushed",
                keep_recent_records=0,
                harness=harness,
            )
            self.assertFalse(pushed.ok)
            self.assertEqual(pushed.reason, "ceiling-not-met")
            self.assertIsNone(pushed.out_path)
            self.assertEqual(pushed.report["harness_tokens"], 20_000)
            self.assertEqual(pushed.report["conversation_budget_tokens"], 50_000)
            self.assertGreater(pushed.report["total_reload_tokens"], 70_000)
            self.assertFalse(pushed.report["ceiling_met"])

            printed = json.loads(
                (root / "archive-pushed" / "compaction-report.json").read_text()
            )
            for key in ("harness_tokens", "conversation_budget_tokens", "total_reload_tokens"):
                self.assertIn(key, printed)
            self.assertEqual(printed["total_reload_tokens"], printed["predicted_reload_tokens"])

    def test_supervisor_reports_harness_budget_and_pointer_basis(self):
        harness = self.harness(mode="deterministic", usage_limit_until=time.time() + 600)
        obj = harness.obj
        obj.harness_baseline_cache = {
            "harness_family": "claude",
            "harness_scope": "helmcortex",
            "harness_tokens": 16_000,
            "harness_source": "measured",
            "harness_files": [
                {"role": "global", "path": "/home/x/.claude/CLAUDE.md", "chars": 15_555},
                {"role": "scope", "path": "/home/x/HelmCortex/CLAUDE.md", "chars": 48_930},
            ],
        }

        self.assertTrue(obj.attempt(command="/compact", purpose="compact"))

        compacted = obj.guard.find("offline-compact:compacted")[-1]
        self.assertEqual(compacted["harness_tokens"], 16_000)
        self.assertEqual(compacted["harness_source"], "measured")
        self.assertEqual(compacted["conversation_budget_tokens"], 54_000)
        self.assertLessEqual(compacted["total_reload_tokens"], 70_000)
        self.assertGreaterEqual(compacted["pointer_stubs"], 1)
        self.assertEqual(compacted["pointers_verified"], compacted["pointer_stubs"])
        self.assertEqual(compacted["pointer_mismatch_count"], 0)

        report = json.loads(
            next(
                iter(Path(obj.offline_compact_root).glob("*/*/archive/compaction-report.json"))
            ).read_text()
        )
        self.assertEqual(report["harness_tokens"], 16_000)
        self.assertEqual(report["conversation_budget_tokens"], 54_000)
        self.assertEqual(report["total_reload_tokens"], report["predicted_reload_tokens"])
        self.assertLessEqual(report["total_reload_tokens"], 70_000)
        self.assertEqual(report["pointer_verification_basis"], "pointer-source")
        self.assertEqual(
            [item["role"] for item in report["harness_files"]], ["global", "scope"]
        )
        self.assertEqual(obj.current_tokens, report["total_reload_tokens"])

    def test_285_record_sequence_does_not_veto_compaction_at_the_trigger(self):
        harness = self.harness(mode="deterministic", usage_limit_until=None)
        obj = harness.obj
        start = harness.transcript.stat().st_size
        sequence = [
            {"type": "user", "uuid": "u-358", "parentUuid": None,
             "sessionId": SESSION, "timestamp": "2026-12-26T11:18:00.000Z",
             "message": {"role": "user", "content": "run the tool"}},
            {"type": "assistant", "uuid": "a-358-think", "parentUuid": "u-358",
             "sessionId": SESSION, "timestamp": "2026-12-26T11:18:01.000Z",
             "message": {"role": "assistant", "content": [
                 {"type": "thinking", "thinking": "work"}]}},
            {"type": "assistant", "uuid": "a-358-tool", "parentUuid": "a-358-think",
             "sessionId": SESSION, "timestamp": "2026-12-26T11:18:02.000Z",
             "message": {"role": "assistant", "id": "msg-358",
                         "content": [{"type": "tool_use", "id": "toolu_358",
                                      "name": "Bash", "input": {}}]}},
            {"type": "call-started", "sessionId": SESSION, "name": "Bash",
             "input": {"command": "true"}, "toolUseId": "toolu_358",
             "lastRowUuid": "a-358-tool", "promptUuid": "u-358",
             "timestamp": "2026-12-26T11:18:03.000Z"},
            {"type": "declined-call", "sessionId": SESSION,
             "call": {"name": "Bash", "input": {"command": "false"},
                      "message": {"role": "assistant", "content": "declined"}}},
            {"type": "call-started", "sessionId": SESSION, "name": "Bash",
             "input": {"command": "true"}, "toolUseId": "toolu_358",
             "lastRowUuid": "a-358-tool", "promptUuid": "u-358",
             "timestamp": "2026-12-26T11:18:04.000Z"},
            {"type": "user", "uuid": "r-358", "parentUuid": "a-358-tool",
             "sessionId": SESSION, "timestamp": "2026-12-26T11:18:05.000Z",
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "toolu_358",
                  "content": "done"}]}},
            {"type": "assistant", "uuid": "a-358-final", "parentUuid": "r-358",
             "sessionId": SESSION, "timestamp": "2026-12-26T11:18:06.000Z",
             "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "finished"}]}},
        ]
        with harness.transcript.open("a", encoding="utf-8") as stream:
            for row in sequence:
                stream.write(json.dumps(row) + "\n")
        for name, factory in (
            ("transcript_gate_pending_types", set),
            ("transcript_gate_tolerated_types", set),
            ("transcript_unknown_types_alerted", set),
            ("transcript_gate_pending_first_at", dict),
        ):
            if not hasattr(obj, name):
                setattr(obj, name, factory())
        obj.transcript_offset = start
        obj.transcript_inode = harness.transcript.stat().st_ino
        obj._tail_transcript()
        self.assertFalse(obj.transcript_gate_blocked)
        self.assertFalse(obj.transcript_gate_active())
        # The turn ended and the seat is now past the cold-boundary wait.
        obj.last_normal_stop = time.time() - 4000
        obj.transcript_activity_at = None
        obj.last_local_input = None
        self.assertEqual(
            self.warm.Supervisor._offline_compact_trigger(obj), (True, "cache-cold")
        )
        with mock.patch.object(
            self.warm, "_offline_compact_module", return_value=None
        ):
            outcome, reason = obj._offline_compact_pass(manual=False)
        self.assertEqual((outcome, reason), ("failed", "module-unavailable"))


class FailureRetryIdleGateTests(AlarmLeakGuard):
    """Round 9 (R-0069, Telegram 11257): a failure retry never runs while the
    seat has been busy.

    A retry armed by schedule_offline_retry fires only after CONTINUOUS idle
    since it was armed -- same completed-turn epoch, no prompt-submit, session,
    transcript or terminal activity since arming -- and only once the full idle
    window has elapsed at fire time.  Any activity cancels the pending retry;
    the next Stop re-arms the normal idle timer.  A channel-delivered prompt
    (a transcript user record with an inbound channel tag, no UserPromptSubmit
    hook) marks the seat active so the gate never sees it idle mid-conversation
    (the 30 Nov ~00:00 retry that alarmed under a live channel turn).
    """

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_retry_idle_gate")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)
        cls.settings = cls.warm._compaction_settings_module()
        assert cls.settings is not None

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def harness(self, **kwargs) -> Harness:
        harness = Harness(self.warm, self.tmp / ("h%d" % len(self.harnesses)), **kwargs)
        self.harnesses.append(harness)
        return harness

    def failing_harness(self, **kwargs) -> Harness:
        """A harness whose deterministic pass always fails (compactor error)."""
        harness = self.harness(mode="deterministic", **kwargs)
        real_compact = self.module.compact

        def boom(*args, **kw):
            raise RuntimeError("compactor exploded")

        self.module.compact = boom
        self.addCleanup(setattr, self.module, "compact", real_compact)
        return harness

    def armed_retry(self):
        """Fail once so retry 1 is armed; return (harness, obj, generation)."""
        harness = self.failing_harness()
        obj = harness.obj
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(obj.offline_compact_retry_count, 1)
        self.assertIsNotNone(obj.timer_deadline)
        self.assertTrue(obj.offline_retry_timer)
        self.assertIsNotNone(obj.offline_retry_armed_at)
        self.assertEqual(
            obj.offline_retry_armed_epoch, (obj.session_id, obj.completed_turn_epoch)
        )
        return harness, obj, obj.timer_generation

    def fire(self, obj, gen):
        """Fire the armed timer the way the run loop does: consume the deadline,
        then call attempt with the armed generation."""
        obj.timer_deadline = None
        obj.timer_kind = None
        return obj.attempt(expected_generation=gen, command="/compact", purpose="compact")

    def test_retry_armed_then_prompt_submit_cancels_it(self):
        harness, obj, _gen = self.armed_retry()
        obj.hold_timer = None
        obj.dialog_timer = None
        reply = obj._handle_event(
            {
                "kind": "event",
                "channel": obj.channel,
                "event": "user-prompt-submit",
                "session_id": obj.session_id,
            }
        )
        self.assertTrue(reply.get("ok"))
        self.assertEqual(obj.status, "active")
        self.assertTrue(obj.turn_open)
        # the pending retry is cancelled: no timer, no retry flag
        self.assertIsNone(obj.timer_deadline)
        self.assertFalse(obj.offline_retry_timer)
        # and the next Stop resets the budget and re-arms the normal idle timer
        reply = obj._handle_event(
            {
                "kind": "event",
                "channel": obj.channel,
                "event": "stop",
                "session_id": obj.session_id,
                "stop_hook_active": False,
            }
        )
        self.assertTrue(reply.get("ok"))
        self.assertEqual(obj.offline_compact_retry_count, 0)
        self.assertEqual(obj.status, "idle")
        self.assertFalse(obj.turn_open)

    def test_retry_with_activity_in_between_never_fires(self):
        for field, reason in [
            ("last_lifecycle_activity", "retry-activity-last_lifecycle_activity"),
            ("last_local_input", "retry-activity-last_local_input"),
            ("transcript_activity_at", "retry-activity-transcript_activity_at"),
            ("last_normal_stop", "retry-activity-last_normal_stop"),
        ]:
            harness, obj, gen = self.armed_retry()
            setattr(obj, field, time.time())  # activity AFTER it was armed
            failures = len(obj.guard.find("offline-compact:failed"))
            self.assertFalse(self.fire(obj, gen), field)
            self.assertEqual(obj.last_gate_rejection_reason, reason, field)
            # the pass did NOT run again: no new failure, nothing injected
            self.assertEqual(len(obj.guard.find("offline-compact:failed")), failures, field)
            self.assertEqual(read_written(harness.read_fd), b"", field)

    def test_retry_refused_on_epoch_change_open_turn_or_open_window(self):
        harness, obj, gen = self.armed_retry()
        obj.completed_turn_epoch += 1  # a new Stop happened since arming
        self.assertFalse(self.fire(obj, gen))
        self.assertEqual(obj.last_gate_rejection_reason, "retry-epoch-changed")

        harness, obj, gen = self.armed_retry()
        obj.turn_open = True  # a prompt turn is open
        self.assertFalse(self.fire(obj, gen))
        self.assertEqual(obj.last_gate_rejection_reason, "retry-turn-open")

        harness, obj, gen = self.armed_retry()
        # no activity since arming, but the anchors are still inside the idle
        # window at fire time: the full window has NOT elapsed
        obj.last_normal_stop = obj.offline_retry_armed_at - 1.0
        obj.last_lifecycle_activity = None
        self.assertFalse(self.fire(obj, gen))
        self.assertEqual(obj.last_gate_rejection_reason, "retry-idle-window-open")

    def test_size_triggered_retry_does_not_wait_fifty_five_minutes(self):
        harness = self.failing_harness(tokens=850_000)
        obj = harness.obj
        obj.current_context_window_tokens = 1_000_000
        obj.cache_idle_seconds = 3300
        obj.last_normal_stop = time.time() - 10
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(obj.offline_compact_retry_count, 1)
        self.assertTrue(obj.offline_retry_timer)
        # Keep the stop anchor inside the 55-minute cache window: the size
        # trigger is due regardless, and the retry may not refuse it.
        obj.last_normal_stop = obj.offline_retry_armed_at - 5.0
        obj.timer_deadline = None
        obj.timer_kind = None
        generation = obj.timer_generation
        self.assertFalse(self.fire(obj, generation))
        self.assertNotEqual(obj.last_gate_rejection_reason, "retry-idle-window-open")
        self.assertEqual(obj.offline_compact_retry_count, 2)
        self.assertTrue(obj.offline_retry_timer)

    def test_retry_after_an_uninterrupted_idle_stretch_fires(self):
        harness, obj, gen = self.armed_retry()
        # continuous idle since arming, and the full window elapsed at fire time
        window = obj.cache_idle_seconds
        old = time.time() - window - 30
        obj.last_normal_stop = old
        obj.last_lifecycle_activity = old
        obj.last_local_input = None
        obj.transcript_activity_at = None
        self.assertTrue(obj.offline_retry_timer)
        failures = len(obj.guard.find("offline-compact:failed"))
        # the retry FIRED: the deterministic pass ran again (and failed again)
        self.assertFalse(self.fire(obj, gen))
        self.assertEqual(len(obj.guard.find("offline-compact:failed")), failures + 1)
        self.assertEqual(obj.offline_compact_retry_count, 2)
        self.assertTrue(obj.offline_retry_timer)  # retry 2 armed by the new failure

    def test_channel_delivered_prompt_marks_the_seat_active_and_cancels_the_retry(self):
        harness = self.failing_harness()
        obj = harness.obj
        obj.hold_timer = None
        obj.dialog_timer = None
        # a normal Stop boundary first (resets the transcript cursor to the end)
        reply = obj._handle_event(
            {
                "kind": "event",
                "channel": obj.channel,
                "event": "stop",
                "session_id": obj.session_id,
                "stop_hook_active": False,
            }
        )
        self.assertTrue(reply.get("ok"))
        obj.transcript_quiescence_deadline = None
        # a failure arms the retry (cache made cold, as the Stop boundary left it)
        obj.last_normal_stop = time.time() - 100
        obj.last_lifecycle_activity = time.time() - 100
        self.assertFalse(obj.attempt(command="/compact", purpose="compact"))
        self.assertTrue(obj.offline_retry_timer)
        self.assertIsNotNone(obj.timer_deadline)
        # a channel-delivered prompt arrives as a transcript user record with an
        # inbound channel tag -- no UserPromptSubmit hook fires for it
        with harness.transcript.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": str(uuid.uuid4()),
                        "channel": "telegram",
                        "message": {"role": "user", "content": "operator ping"},
                    }
                )
                + "\n"
            )
        obj._tail_transcript()
        # the seat is now ACTIVE with an open turn: the gate can no longer see
        # it as idle mid-conversation (the 30 Nov ~00:00 shape)
        self.assertEqual(obj.status, "active")
        self.assertTrue(obj.turn_open)
        self.assertFalse(obj.activity_only_active)
        self.assertIn("channel-prompt-turn-open", obj.guard.names())
        # the pending retry was cancelled by the activity
        self.assertIsNone(obj.timer_deadline)
        self.assertFalse(obj.offline_retry_timer)
        # and even a fired generation is refused as session-active, not run
        failures = len(obj.guard.find("offline-compact:failed"))
        self.assertFalse(self.fire(obj, obj.timer_generation))
        self.assertEqual(obj.last_gate_rejection_reason, "session-active")
        self.assertEqual(len(obj.guard.find("offline-compact:failed")), failures)
        self.assertEqual(read_written(harness.read_fd), b"")

    def test_offline_retry_continuous_idle_gate_reasons(self):
        import types
        from unittest import mock

        mod = self.settings
        base = dict(
            session_id="s",
            completed_turn_epoch=3,
            turn_open=False,
            last_normal_stop=1000.0,
            last_local_input=None,
            last_lifecycle_activity=1000.0,
            transcript_activity_at=None,
            cache_idle_seconds=60.0,
            offline_retry_armed_at=1010.0,
            offline_retry_armed_epoch=("s", 3),
        )

        def owner(**overrides):
            return types.SimpleNamespace(**{**base, **overrides})

        with mock.patch.object(mod, "time") as clock:
            clock.time.return_value = 1070.0  # full 60 s window elapsed
            self.assertEqual(mod.offline_retry_continuous_idle(owner()), (True, "continuous-idle"))
            clock.time.return_value = 1030.0  # window still open at fire time
            self.assertEqual(
                mod.offline_retry_continuous_idle(owner()), (False, "idle-window-open")
            )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(offline_retry_armed_at=None)),
            (False, "not-armed"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(offline_retry_armed_epoch=("s", 4))),
            (False, "epoch-changed"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(completed_turn_epoch=4)),
            (False, "epoch-changed"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(turn_open=True)), (False, "turn-open")
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(last_lifecycle_activity=1020.0)),
            (False, "activity-last_lifecycle_activity"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(last_local_input=1020.0)),
            (False, "activity-last_local_input"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(transcript_activity_at=1020.0)),
            (False, "activity-transcript_activity_at"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(last_normal_stop=1020.0)),
            (False, "activity-last_normal_stop"),
        )
        self.assertEqual(
            mod.offline_retry_continuous_idle(owner(cache_idle_seconds=None)),
            (False, "window-unmeasured"),
        )





class StubRanker:
    """A deterministic relevance selector for tests (no endpoint, no guessing)."""

    def __init__(self, scores: dict[str, float], module):
        self.scores = scores
        self.module = module

    def rank(self, candidates):
        keys = [candidate.key for candidate in candidates]
        return self.module.RankOutcome(
            scores={key: self.scores.get(key, 0.5) for key in keys},
            selector="decider:stub",
            status="ok",
            endpoint="stub",
            latency_ms=0,
            answered=len(keys),
        )


class FakeSelector:
    def __init__(self):
        self.registered = []
        self.unregistered = []

    def register(self, fileobj, events, data=None):
        self.registered.append((fileobj, data))
        return type("Key", (), {"data": data})()

    def unregister(self, fileobj):
        self.unregistered.append(fileobj)

    def select(self, timeout=None):
        return []


class StopFailureOwnershipTests(AlarmLeakGuard):
    def test_failed_stop_keeps_pid_and_pty(self):
        from unittest.mock import patch
        import types
        import itertools
        warm = load_module(WARM, "warm_stop_ownership_test")
        owner = types.SimpleNamespace(pid=42, master_fd=8, child_status=None,
            child_tty="pty", child_tty_device=1, _guard_offline=lambda *a, **k:None,
            _detach_master_fd=lambda:self.fail("failed stop detached a live PTY"))
        ticks = itertools.count(0, 100)
        owner._exit_via_pty = lambda pid: {"sent": False, "dialog": False, "choice": None}
        with patch.object(warm, "child_alive", return_value=True), \
             patch.object(warm.os, "killpg"), patch.object(warm.os, "waitpid", return_value=(0,0)), \
             patch.object(warm, "monotonic", side_effect=lambda:next(ticks)):
            self.assertFalse(warm.Supervisor._stop_child_for_relaunch(owner))
        self.assertEqual((owner.pid, owner.master_fd, owner.child_tty), (42, 8, "pty"))


class Round11QueuedItemsTests(AlarmLeakGuard):
    """Round 11 queue (Telegram 11314 / 11351, ruling R-0069): the relaunch
    enumerates the child's background shells (processes plus the task output
    files) into the handover note and the guard log, sends /exit and answers
    the background-work dialog ONLY with 'Exit and stop tasks'; compaction
    always runs inside the cache window (no deferral for background shells or
    agents); every child keeps Claude's native automatic and idle compaction
    disabled while the deterministic engine owns compaction."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_round11_queue")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def harness(self, **kwargs) -> Harness:
        harness = Harness(self.warm, self.tmp, **kwargs)
        self.harnesses.append(harness)
        return harness

    # -- the /exit dialog (fake pane) ---------------------------------------

    def _pane(self):
        import pty

        class PtyEnd:
            def __init__(self, fd):
                self.fd = fd

            def fileno(self):
                return self.fd

            def sendall(self, data):
                os.write(self.fd, data)

            def recv(self, size):
                return os.read(self.fd, size)

            def setblocking(self, value):
                os.set_blocking(self.fd, value)

            def settimeout(self, value):
                os.set_blocking(self.fd, value is not None)

            def close(self):
                os.close(self.fd)

        master, slave = pty.openpty()
        # Claude Code's TUI holds its tty raw, so it reads Enter as "\r". A
        # cooked slave would turn the supervisor's "\r" into "\n" (ICRNL), and
        # the tests would assert on the line discipline, not on what was sent.
        import tty
        tty.setraw(slave)
        pane, fake = PtyEnd(master), PtyEnd(slave)
        self.addCleanup(pane.close)
        self.addCleanup(fake.close)
        return pane, fake

    def _pane_owner(self, pane):
        """A SimpleNamespace owner with the real _exit_via_pty/_pty_drain bound."""
        import types
        warm = self.warm
        owner = types.SimpleNamespace(pid=os.getpid(), master_fd=pane.fileno())
        owner._exit_via_pty = types.MethodType(warm.Supervisor._exit_via_pty, owner)
        owner._pty_drain = types.MethodType(warm.Supervisor._pty_drain, owner)
        return owner

    def _read_pane(self, fake) -> bytes:
        fake.setblocking(False)
        written = b""
        try:
            while True:
                chunk = fake.recv(4096)
                if not chunk:
                    break
                written += chunk
        except BlockingIOError:
            pass
        return written

    def test_exit_dialog_is_answered_exit_and_stop_tasks_never_background(self):
        import threading
        warm = self.warm
        pane, fake = self._pane()
        owner = self._pane_owner(pane)
        dialog = (
            b"Background work is running \xe2\x80\xa6  "
            b"1. Exit and stop tasks  2. Move to background and exit  3. Stay"
        )

        def feed():
            try:
                fake.sendall(dialog)
            except OSError:
                pass

        thread = threading.Thread(target=feed)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        with mock.patch.object(warm, "OFFLINE_COMPACT_STOP_GRACE_SECONDS", 0.6):
            report = warm.Supervisor._exit_via_pty(owner, os.getpid())
        written = self._read_pane(fake)
        self.assertTrue(report["sent"])
        self.assertTrue(report["dialog"])
        self.assertEqual(report["choice"], "exit-and-stop-tasks")
        self.assertIn(b"/exit\r", written)
        self.assertIn(b"1\r", written)       # "Exit and stop tasks"
        self.assertNotIn(b"2\r", written)    # never "Move to background"

    def test_exit_without_dialog_sends_only_the_exit_command(self):
        warm = self.warm
        pane, fake = self._pane()
        owner = self._pane_owner(pane)
        with mock.patch.object(warm, "OFFLINE_COMPACT_STOP_GRACE_SECONDS", 0.2):
            report = warm.Supervisor._exit_via_pty(owner, os.getpid())
        written = self._read_pane(fake)
        self.assertEqual(written, b"/exit\r")
        self.assertTrue(report["sent"])
        self.assertFalse(report["dialog"])
        self.assertIsNone(report["choice"])

    def test_relaunch_asks_exit_and_logs_the_dialog_choice_never_background(self):
        import itertools
        import threading
        import types
        warm = self.warm
        pane, fake = self._pane()
        events = []
        state = {"alive": True}

        def fake_alive(pid):
            return state["alive"]

        received = []

        dialog = (
            b"Background work is running \xe2\x80\xa6  "
            b"1. Exit and stop tasks  2. Move to background and exit  3. Stay"
        )

        def feed():
            # the fake pane paints the dialog, then "exits" once the
            # supervisor answers option 1
            data = b""
            fake.settimeout(2.0)
            try:
                fake.sendall(dialog)
                while b"1\r" not in data:
                    chunk = fake.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                    received.append(chunk)
            except OSError:
                pass
            state["alive"] = False

        thread = threading.Thread(target=feed)
        thread.start()
        self.addCleanup(thread.join, 3.0)
        owner = types.SimpleNamespace(
            pid=os.getpid(), master_fd=pane.fileno(), child_status=None,
            child_tty=None, child_tty_device=None, last_exit_dialog=None,
            _guard_offline=lambda *a, **k: None,
            _guard_log=lambda event, **fields: events.append((event, fields)),
            _detach_master_fd=lambda: None,
        )
        owner._exit_via_pty = types.MethodType(warm.Supervisor._exit_via_pty, owner)
        owner._pty_drain = types.MethodType(warm.Supervisor._pty_drain, owner)
        ticks = itertools.count(0, 0.05)
        with mock.patch.object(warm, "child_alive", fake_alive), \
             mock.patch.object(warm.os, "killpg"), \
             mock.patch.object(warm.os, "waitpid", return_value=(0, 0)), \
             mock.patch.object(warm, "monotonic", side_effect=lambda: next(ticks)), \
             mock.patch.object(warm, "OFFLINE_COMPACT_STOP_GRACE_SECONDS", 2.0):
            ok = warm.Supervisor._stop_child_for_relaunch(owner)
        written = b"".join(received)
        self.assertTrue(ok)
        self.assertIn(b"/exit\r", written)
        self.assertIn(b"1\r", written)
        self.assertNotIn(b"2\r", written)
        dialog_events = [fields for event, fields in events if event == "exit-dialog"]
        self.assertEqual(len(dialog_events), 1)
        self.assertTrue(dialog_events[0]["dialog"])
        self.assertEqual(dialog_events[0]["choice"], "exit-and-stop-tasks")
        self.assertEqual(owner.last_exit_dialog["choice"], "exit-and-stop-tasks")

    # -- the background-shell handover record --------------------------------

    def test_background_handover_records_alive_state_and_task_output_files(self):
        import types
        warm = self.warm
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        try:
            obj.pid = os.getpid()  # the sleep runs as a descendant of it
            obj.status = "active"
            obj.activity_only_active = True  # only a background Notification
            obj.turn_open = False
            obj.cache_idle_seconds = 60
            obj.last_normal_stop = time.time() - 100  # cold cache: due
            # hermetic task output files under a fake home
            home = self.tmp / "home"
            task = home / ".claude" / "tasks" / "task-xyz"
            task.mkdir(parents=True)
            (task / "1.json").write_text(
                "\n".join("output line %d" % index for index in range(30)) + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(warm.pathlib.Path, "home", return_value=home):
                self.assertTrue(obj.attempt(obj.timer_generation))
            tasks = obj.guard.find("offline-compact:background-tasks")[0]["tasks"]
            processes = [item for item in tasks if item.get("kind") == "process"]
            self.assertTrue(any(
                item["alive"] and "sleep" in item["command"]
                and item["output_path"] is None and item["tail"] == []
                for item in processes
            ), tasks)
            outputs = [item for item in tasks if item.get("kind") == "task-output"]
            self.assertEqual(len(outputs), 1)
            self.assertTrue(outputs[0]["output_path"].endswith("task-xyz/1.json"))
            self.assertEqual(outputs[0]["command"], "task-xyz")
            self.assertEqual(len(outputs[0]["tail"]), 20)  # the last 20 lines
            self.assertEqual(outputs[0]["tail"][-1], "output line 29")
            notes = list((self.tmp / "state").rglob("handover.json"))
            self.assertEqual(len(notes), 1)
            note = json.loads(notes[0].read_text(encoding="utf-8"))
            self.assertEqual(note["schema"], "dotcortex.compaction-handover.v2")
            self.assertEqual(note["exit_dialog"], "exit-and-stop-tasks")
            self.assertEqual(note["tasks"], tasks)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_compaction_runs_inside_the_cache_window_despite_background_work(self):
        # No deferral for background shells or agents: a seat active only via
        # a background task still compacts when the cache window went cold.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        try:
            obj.pid = os.getpid()
            obj.status = "active"
            obj.activity_only_active = True
            obj.turn_open = False
            obj.cache_idle_seconds = 60
            obj.last_normal_stop = time.time() - 100  # cold: due inside the window
            self.assertTrue(obj.attempt(obj.timer_generation))
            trigger = obj.guard.find("offline-compact:trigger")[-1]
            self.assertTrue(trigger["due"])
            self.assertEqual(trigger["trigger"], "cache-cold")
            self.assertIn("offline-compact:relaunched", obj.guard.names())
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


    # -- the official per-seat native-compaction fallback --------------------

    def test_native_fallback_names_env_and_state_listing(self):
        warm = self.warm
        with tempfile.TemporaryDirectory() as directory:
            names = Path(directory) / "native-compaction-fallback"
            names.write_text("Auryn\nFable\n\n", encoding="utf-8")
            with mock.patch.object(warm, "NATIVE_COMPACTION_FALLBACK_FILE", names):
                self.assertEqual(warm.native_compaction_fallback_names(), ["auryn", "fable"])
                with mock.patch.dict(os.environ, {"CLAUDE_WARM_HERDR_AGENT": "Auryn"}):
                    self.assertTrue(warm._native_compaction_fallback())
                with mock.patch.dict(os.environ, {"CLAUDE_WARM_HERDR_AGENT": "opus"}):
                    self.assertFalse(warm._native_compaction_fallback())
            with mock.patch.dict(os.environ, {"CLAUDE_WARM_NATIVE_COMPACTION_FALLBACK": "1"}):
                self.assertTrue(warm._native_compaction_fallback())
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.socket_path = self.tmp / "control.sock"
        obj.guard_log_path = self.tmp / "guard.jsonl"
        obj.debug_log_path = None
        obj.herdr = type("Herdr", (), {"state": lambda self: {}, "agent": ""})()
        obj.preservation_federation = type("Fed", (), {"state": lambda self: {}})()
        for name, value in (
            ("channel_specs", ()), ("channel_health", {}), ("channel_marker_seen", False),
            ("channel_turn_seen", False), ("channel_attach_checked", None),
            ("channel_attach_deadline", None), ("accepted_development_channels", ()),
            ("development_channel_accept_deadline", None),
            ("development_channel_accepted_at", None), ("last_channel_activity", None),
            ("last_channel_death", None), ("last_channel_event", None),
            ("last_local_input_classification", None), ("last_rearm_reason", None),
            ("preservation_expected_epoch", None), ("preservation_failure", None),
            ("preservation_reservation_id", None),
            ("recovery_attempts", 0), ("recovery_reload_attempted", False),
            ("screen_state", None), ("status_timestamp", None),
            ("status_snapshot_epoch", None), ("status_snapshot_error_epoch", None),
            ("cache_profile_requested", None), ("transcript_quiescence_at", None),
        ):
            if not hasattr(obj, name):
                setattr(obj, name, value)
        for _attempt in range(40):
            try:
                state = obj.state()
                break
            except AttributeError as error:
                setattr(obj, str(error).split("'")[-2], None)
        else:
            self.fail("state() kept missing attributes")
        self.assertIn("native_compaction_fallback", state)
        self.assertIn("native_compaction_fallback_seats", state)
        self.assertIsInstance(state["native_compaction_fallback_seats"], list)
        self.assertEqual(state["offline_size_trigger_fraction"], 0.85)

    def test_native_fallback_launch_guard_line_and_byte_exact_argv(self):
        warm = self.warm
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj._log_native_fallback_launch()
        self.assertEqual(obj.guard.find("native-fallback:on"), [])
        with mock.patch.object(warm, "NATIVE_COMPACTION_FALLBACK", True):
            obj._log_native_fallback_launch()
            events = obj.guard.find("native-fallback:on")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["seat"], obj.channel)
            self.assertEqual(obj._child_argv(), ["claude", "--resume", SESSION])

    def test_native_fallback_refusal_is_exempt_and_never_injects_compact(self):
        warm = self.warm
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.cache_idle_seconds = 60
        obj.last_normal_stop = time.time() - 100
        with mock.patch.object(warm, "NATIVE_COMPACTION_FALLBACK", True):
            self.assertFalse(obj.attempt(obj.timer_generation))
            refused = obj.guard.find("offline-compact:refused")
            self.assertEqual([item["reason"] for item in refused], ["native-fallback"])
            self.assertEqual(obj.offline_refusal_recheck_count, 0)
            self.assertIsNone(obj.timer_deadline)
            self.assertIsNone(obj.offline_stall_due_at)
            self.assertEqual(read_written(harness.read_fd), b"")
            obj.last_gate_rejection_reason = "native-fallback"
            obj.offline_stall_due_at = time.time() - warm.OFFLINE_STALL_SECONDS - 30
            obj._check_offline_stall()
            self.assertEqual(obj.guard.find("offline-compact:stalled"), [])
            self.assertIsNone(obj.offline_stall_due_at)
        self.assertIn("native-fallback", warm.OFFLINE_COMPACT_REFUSALS)

    def test_native_fallback_compact_boundary_is_never_a_tripwire(self):
        warm = self.warm
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        size_before = harness.transcript.stat().st_size
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": str(uuid.uuid4()),
            "parentUuid": None,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "compactMetadata": {"postTokens": 4321},
        }
        with harness.transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(boundary) + "\n")
        obj.transcript_inode = harness.transcript.stat().st_ino
        obj.transcript_offset = size_before
        with mock.patch.object(warm, "NATIVE_COMPACTION_FALLBACK", True):
            obj._tail_transcript()
        self.assertEqual(len(obj.guard.find("native-fallback:compact-boundary")), 1)
        self.assertFalse(obj.transcript_gate_blocked)
        self.assertEqual(obj.post_compact_baseline_tokens, 4321)

class CapacityTriggerTests(AlarmLeakGuard):
    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "warm_capacity_trigger")
        cls.mod = cls.warm._compaction_settings_module()

    def owner(self):
        import types
        return types.SimpleNamespace(session_id=SESSION, enabled=True, dirty=True, status="idle",
            last_normal_stop=time.time()-10, completed_turn_epoch=1, compacting=False,
            recovery_pending=False, transcript_quiescence_deadline=None,
            mailcortex_input_dirty=False, offline_compact_retry_count=0,
            current_tokens=170000, current_context_window_tokens=200000,
            screen_classifier=types.SimpleNamespace(prompt_input_state=lambda:"empty"),
            _pty_still_owned=lambda:True,
            _read_snapshot=lambda:({},None), timer_deadline=time.time()+3300,
            timer_generation=1, timer_kind="compact", _guard_log=lambda *a,**k:None,
            _write_state=lambda:None)

    def test_exact_eighty_five_percent_for_each_reported_capacity(self):
        for capacity,threshold in [(1000000,850000),(200000,170000)]:
            self.assertEqual(self.mod.size_trigger_tokens(capacity), threshold)
            for tokens,expected in [(threshold-1,False),(threshold,True),(threshold+1,True)]:
                owner=self.owner();owner.current_context_window_tokens=capacity;owner.current_tokens=tokens
                self.assertEqual(self.mod.size_due(owner),expected)
        for capacity in [None,True,False,0,-1,200000.5,"200000"]:
            self.assertEqual(self.mod.size_trigger_tokens(capacity),0)

    def test_single_named_figure_drives_trigger_fraction_and_armed_message(self):
        self.assertEqual(self.mod.OFFLINE_SIZE_TRIGGER_PERCENT, 85)
        self.assertEqual(self.mod.size_trigger_fraction(), 0.85)
        for capacity, threshold in ((200_000, 170_000), (1_000_000, 850_000),
                                    (200_001, 170_001)):
            self.assertEqual(self.mod.size_trigger_tokens(capacity), threshold)
        events = []
        owner = self.owner()
        owner.current_context_window_tokens = 200_000
        owner.current_tokens = 170_000
        owner.timer_deadline = None
        owner.timer_kind = None
        owner._guard_log = lambda event, **fields: events.append((event, fields))
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        armed = [fields for event, fields in events if event == "offline-compact:size-armed"]
        self.assertEqual(len(armed), 1)
        self.assertEqual(armed[0]["fraction"], self.mod.size_trigger_fraction())
        self.assertEqual(armed[0]["fraction"], 0.85)
        self.assertEqual(armed[0]["trigger_tokens"], 170_000)

    def test_pressure_shortens_ttl_and_late_capacity_can_arm(self):
        owner=self.owner();owner.current_context_window_tokens=None
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        owner.current_context_window_tokens=200000
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        self.assertLess(owner.timer_deadline-time.time(),1)
        self.assertFalse(self.mod.schedule_size_compaction(owner))

    def test_pressure_preserves_active_draft_and_retry_guards(self):
        for field,value in [("status","active"),("mailcortex_input_dirty",True),
                            ("offline_compact_retry_count",1),("completed_turn_epoch",0),
                            ("recovery_pending",True),("transcript_quiescence_deadline",time.time()+1)]:
            owner=self.owner();setattr(owner,field,value);deadline=owner.timer_deadline
            self.assertFalse(self.mod.schedule_size_compaction(owner),(field,value))
            self.assertEqual(owner.timer_deadline,deadline)
        # idle-is-idle (2026-12-11): a draft in the input box never refuses
        # compaction -- the pressure arms exactly as on an empty prompt.
        owner=self.owner();owner.screen_classifier.prompt_input_state=lambda:"dirty"
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        owner=self.owner();owner._read_snapshot=lambda:(None,"status-session-mismatch")
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        owner=self.owner();owner.offline_size_attempt_epoch=(owner.session_id,owner.completed_turn_epoch)
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        owner.completed_turn_epoch += 1
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        owner=self.owner();owner.offline_size_attempt_epoch=(owner.session_id,owner.completed_turn_epoch)
        owner.session_id="new-session"
        self.assertTrue(self.mod.schedule_size_compaction(owner))

    def test_fresh_pressure_is_not_deferred_by_cache_refresh(self):
        from unittest.mock import patch
        owner=self.owner();owner.current_model="claude-test";owner.cache_profile="long"
        owner.cache_policy={"mode":"old"};owner._idle_anchor=lambda:time.time()-10
        with patch.object(self.warm,"measured_cache_window",return_value=(3300,3600,{"mode":"test"})):
            self.assertTrue(self.warm.Supervisor._refresh_cache_policy_for_action(owner))
        self.assertEqual(owner.timer_generation,1)

    def test_stale_pressure_callback_cannot_start_a_pass(self):
        owner=self.owner();owner.timer_generation=2
        self.assertFalse(self.warm.Supervisor.attempt(owner,expected_generation=1))
        self.assertEqual(owner.last_gate_rejection_reason,"stale-timer")

    def test_missing_or_foreign_snapshot_clears_cached_capacity(self):
        owner=self.owner();owner.channel="claude-test";owner.session_id=SESSION
        with tempfile.TemporaryDirectory() as tmp:
            owner.snapshot_path=Path(tmp)/"status.json"
            self.assertIsNotNone(self.warm.Supervisor._read_snapshot(owner)[1])
            self.assertIsNone(owner.current_context_window_tokens)
            owner.current_context_window_tokens=1000000
            owner.snapshot_path.write_text(json.dumps({"channel":owner.channel,"session_id":"foreign"}))
            self.assertEqual(self.warm.Supervisor._read_snapshot(owner)[1],"status-session-mismatch")
            self.assertIsNone(owner.current_context_window_tokens)
            # Review finding (c): a bool, NaN, +/-inf, negative or non-numeric
            # update_timestamp is invalid telemetry; the cached capacity is
            # cleared with it so the pressure trigger cannot fire on it.
            def snap(**over):
                payload={"channel":owner.channel,"session_id":owner.session_id,
                         "current_input_context_tokens":170000,
                         "context_window_tokens":200000,
                         "update_timestamp":time.time()}
                payload.update(over)
                owner.snapshot_path.write_text(json.dumps(payload))
                return self.warm.Supervisor._read_snapshot(owner)
            for bad in (True,False,0,-1,"now",None,float("nan"),float("inf"),float("-inf"),1e999):
                payload,error=snap(update_timestamp=bad)
                self.assertEqual(error,"status-timestamp-invalid",bad)
                self.assertIsNone(payload,bad)
                self.assertIsNone(owner.current_context_window_tokens,bad)
                self.assertFalse(self.mod.size_due(owner),bad)
            # ...and an unusable capacity value is dropped the same way.
            for bad_capacity in (None,True,False,0,-1,200000.5,"200000"):
                payload,error=snap(context_window_tokens=bad_capacity)
                self.assertIsNone(error,bad_capacity)
                self.assertIsNone(owner.current_context_window_tokens,bad_capacity)
                self.assertFalse(self.mod.size_due(owner),bad_capacity)
            # A fresh, valid snapshot still reports capacity and arms the trigger.
            payload,error=snap()
            self.assertIsNone(error)
            self.assertEqual(owner.current_context_window_tokens,200000)
            self.assertTrue(self.mod.size_due(owner))

    def test_once_per_stop_marker_is_keyed_by_session_id_and_epoch(self):
        # Review finding (a): the once-per-Stop marker carries BOTH the session
        # id and the turn epoch, so a new session that reuses an epoch number
        # never inherits an old Stop's marker.
        owner=self.owner();owner.offline_size_attempt_epoch=(owner.session_id,owner.completed_turn_epoch)
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        owner.session_id="new-session"  # same epoch number, different session
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        owner=self.owner();owner.offline_size_attempt_epoch=("other-session",owner.completed_turn_epoch+1)
        self.assertTrue(self.mod.schedule_size_compaction(owner))

    def test_below_eighty_five_and_unknown_window_leave_the_fifty_five_minute_wait_alone(self):
        for tokens, window in ((169_999, 200_000), (849_999, 1_000_000), (999_999, None)):
            owner = self.owner()
            owner.current_tokens = tokens
            owner.current_context_window_tokens = window
            deadline = owner.timer_deadline
            self.assertFalse(self.mod.schedule_size_compaction(owner), (tokens, window))
            self.assertEqual(owner.timer_deadline, deadline, (tokens, window))
            self.assertEqual(owner.timer_kind, "compact")
            owner.timer_deadline = None
            owner.timer_kind = None
            self.assertEqual(
                self.mod.offline_compact_due(
                    status="idle", idle_age=10, cache_idle_seconds=3300,
                    usage_limited=False, current_tokens=tokens,
                    context_window_tokens=window),
                (False, "cache-warm"), (tokens, window))
        for tokens, window in ((170_000, 200_000), (850_000, 1_000_000)):
            owner = self.owner()
            owner.current_tokens = tokens
            owner.current_context_window_tokens = window
            owner.timer_deadline = None
            owner.timer_kind = None
            self.assertTrue(self.mod.schedule_size_compaction(owner), (tokens, window))
            self.assertEqual(owner.timer_kind, "compact")

    def test_status_written_a_few_seconds_before_stop_still_arms_same_turn(self):
        warm = self.warm
        with tempfile.TemporaryDirectory() as tmp:
            owner = self.owner()
            owner.channel = "claude-test"
            owner.session_id = SESSION
            owner.snapshot_path = Path(tmp) / "status.json"
            owner.last_normal_stop = 1000.0
            owner.completed_turn_epoch = 4
            owner.status_snapshot_epoch = None
            owner.status_snapshot_error_epoch = None
            owner.timer_deadline = None
            owner.timer_kind = None
            owner._read_snapshot = warm.Supervisor._read_snapshot.__get__(owner)

            def write(timestamp):
                owner.snapshot_path.write_text(json.dumps({
                    "channel": owner.channel, "session_id": owner.session_id,
                    "model": "claude-test",
                    "current_input_context_tokens": 850_000,
                    "context_window_tokens": 1_000_000,
                    "update_timestamp": timestamp,
                }), encoding="utf-8")

            # The status line was written 5 seconds before the Stop: it still
            # reads the 85% pressure and arms in the same turn.
            write(995.0)
            with mock.patch.object(warm, "now", return_value=1010.0), \
                    mock.patch.object(time, "time", return_value=1010.0):
                self.assertTrue(self.mod.schedule_size_compaction(owner))
                self.assertIsNone(owner.status_snapshot_error_epoch)
                self.assertEqual(owner.timer_kind, "compact")
            # A genuinely stale snapshot (120 s before the Stop) is refused,
            # but the error is not cached for the whole turn: a fresh reading
            # recovers the same epoch.
            owner.status_snapshot_epoch = None
            owner.timer_deadline = None
            owner.timer_kind = None
            write(880.0)
            with mock.patch.object(warm, "now", return_value=4600.0), \
                    mock.patch.object(time, "time", return_value=4600.0):
                self.assertFalse(self.mod.schedule_size_compaction(owner))
                self.assertIsNone(owner.status_snapshot_error_epoch)
            write(4600.0)
            with mock.patch.object(warm, "now", return_value=4600.0), \
                    mock.patch.object(time, "time", return_value=4600.0):
                self.assertTrue(self.mod.schedule_size_compaction(owner))

    def test_pressure_safety_keeps_open_turn_unanswered_tool_and_typing_out(self):
        owner = self.owner()
        owner.turn_open = True
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        owner = self.owner()
        owner.last_local_input = time.time() - 5.0
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.jsonl"
            path.write_text(json.dumps({
                "type": "assistant",
                "message": {"id": "m", "content": [
                    {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}]},
            }) + "\n", encoding="utf-8")
            owner = self.owner()
            owner.transcript_path = path
            owner._size_trigger_blocked = (
                self.warm.Supervisor._size_trigger_blocked.__get__(owner))
            self.assertFalse(self.mod.schedule_size_compaction(owner))
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({
                    "type": "user",
                    "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "t", "content": "ok"}]},
                }) + "\n")
            self.assertTrue(self.mod.schedule_size_compaction(owner))

    def test_failed_unsubmitted_wake_releases_arming_only_after_a_later_turn(self):
        delivery = {"request_id": "req", "status": "unknown", "epoch": 1,
                    "stage": "render", "reason": "draft-not-observed",
                    "submit_attempted": False, "text": "wake text"}
        # The same failed wake before any later turn ended still blocks arming.
        owner = self.owner()
        owner.completed_turn_epoch = 1
        owner.mailcortex_input_dirty = True
        owner.mailcortex_delivery = dict(delivery)
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        # Once a later completed turn exists it no longer blocks arming, and
        # the unknown receipt is never altered (no resend, no consumption).
        owner.completed_turn_epoch = 2
        owner.last_normal_stop = time.time() - 10
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        self.assertTrue(owner.mailcortex_input_dirty)
        self.assertEqual(owner.mailcortex_delivery["status"], "unknown")
        self.assertEqual(owner.mailcortex_delivery["submit_attempted"], False)
        self.assertEqual(owner.mailcortex_delivery["text"], "wake text")
        # A sent wake, a missing submit_attempted or a truly unknown state
        # keeps blocking arming exactly as today.
        for patch in ({"submit_attempted": True}, {"submit_attempted": "missing"},
                      {"status": "unknown", "submit_attempted": None}):
            blocked = self.owner()
            blocked.completed_turn_epoch = 2
            blocked.last_normal_stop = time.time() - 10
            blocked.mailcortex_input_dirty = True
            blocked.mailcortex_delivery = dict(delivery)
            if patch.get("submit_attempted") == "missing":
                blocked.mailcortex_delivery.pop("submit_attempted")
            else:
                blocked.mailcortex_delivery.update(patch)
            self.assertFalse(self.mod.schedule_size_compaction(blocked), patch)

    def test_owner_input_quiet_logs_which_condition_vetoed(self):
        """Round 5 (item 3 watch): a veto names the condition that fired --
        queued input, PTY readable via select, or status not idle -- in the
        guard event's fields, so a spurious veto (a repainting TUI) can be
        told from a real one.  idle-is-idle (2026-12-11): a draft in the
        input box is NOT a veto -- the screen classification never refuses
        compaction; the supervisor only uses it to preserve the draft."""
        import types
        cases = [
            ({"mailcortex_input_dirty": True}, "queued-input"),
            ({"selector": types.SimpleNamespace(select=lambda timeout: [("master",)])}, "pty-readable"),
            ({"status": "active"}, "status-not-idle"),
        ]
        for patch, condition in cases:
            owner = self.owner()
            events = []
            owner._guard_log = lambda event, **fields: events.append((event, fields))
            for key, value in patch.items():
                setattr(owner, key, value)
            self.assertFalse(self.mod.owner_input_quiet(owner), patch)
            self.assertIn(("owner-input-not-quiet", {"condition": condition}), events, patch)
            # clearing the condition makes the seat quiet again
            for key in patch:
                if key == "screen_classifier":
                    owner.screen_classifier = types.SimpleNamespace(prompt_input_state=lambda: "empty")
                elif key == "selector":
                    owner.selector = None
                else:
                    setattr(owner, key, {"status": "idle", "mailcortex_input_dirty": False}[key])
            self.assertTrue(self.mod.owner_input_quiet(owner), patch)
        # A draft does not veto (idle-is-idle): the seat stays quiet and no
        # owner-input-not-quiet event is logged for the prompt box.
        owner = self.owner()
        events = []
        owner._guard_log = lambda event, **fields: events.append((event, fields))
        owner.screen_classifier = types.SimpleNamespace(prompt_input_state=lambda: "dirty")
        self.assertTrue(self.mod.owner_input_quiet(owner))
        self.assertNotIn(("owner-input-not-quiet", {"condition": "draft"}), events)

    def test_the_snapshot_read_is_cached_per_stop_epoch(self):
        """Round 5 (item 4 nit): the idle loop runs schedule_size_compaction every
        tick; the _read_snapshot result is cached per Stop epoch, so the state is
        not rewritten on every tick."""
        owner = self.owner()
        reads = []

        def snap():
            reads.append(1)
            owner.status_snapshot_epoch = owner.completed_turn_epoch
            return ({}, None)

        owner._read_snapshot = snap
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        self.assertEqual(len(reads), 1)
        owner.timer_deadline = None  # the fire consumed the timer
        owner.timer_kind = None
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        self.assertEqual(len(reads), 1, "the second tick must reuse the cached snapshot")
        # a NEW Stop epoch re-reads exactly once
        owner.completed_turn_epoch += 1
        owner.status_snapshot_epoch = None
        owner.timer_deadline = None
        owner.timer_kind = None
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        self.assertEqual(len(reads), 2)

    def test_a_cached_snapshot_read_is_never_a_cached_decision(self):
        """Round 6 (R5-1, BLOCKING): the snapshot READ is cached per Stop epoch,
        never the 85% decision.  A tick just below 85% of the window returns
        False even when the read is already cached for this epoch, and a second
        tick in the same epoch returns False too; the due case still arms.  A
        read that failed in this epoch is cached as failed and never counts as
        valid."""
        owner = self.owner()
        owner.current_tokens = 169_999  # just below 85% of the 200k window: NOT due
        owner.timer_deadline = None
        owner.timer_kind = None
        reads = []

        def snap():
            reads.append(1)
            owner.status_snapshot_epoch = owner.completed_turn_epoch
            return ({}, None)

        owner._read_snapshot = snap
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        self.assertEqual(len(reads), 1)
        self.assertIsNone(owner.timer_deadline)
        self.assertIsNone(owner.timer_kind)
        # second tick in the SAME epoch: the read is cached, but the decision is
        # re-evaluated on the stored tokens -- still False, no arm
        self.assertFalse(self.mod.schedule_size_compaction(owner))
        self.assertEqual(len(reads), 1, "the read is cached; the decision is not")
        self.assertIsNone(owner.timer_deadline)
        self.assertIsNone(owner.timer_kind)
        # the existing due case still arms (exactly 85%)
        owner.current_tokens = 170_000
        self.assertTrue(self.mod.schedule_size_compaction(owner))
        self.assertEqual(owner.timer_kind, "compact")
        # a failed read is cached per epoch too: it never arms and is not
        # retried within the same epoch
        failing = self.owner()
        failing.current_tokens = 170_000  # would be due if the read were valid
        failing.timer_deadline = None
        failing.timer_kind = None
        attempts = []

        def bad_snap():
            attempts.append(1)
            return (None, "status-session-mismatch")

        failing._read_snapshot = bad_snap
        self.assertFalse(self.mod.schedule_size_compaction(failing))
        self.assertIsNone(failing.timer_kind)
        self.assertFalse(self.mod.schedule_size_compaction(failing))
        self.assertEqual(len(attempts), 1, "a failed read is cached per epoch too")
        self.assertIsNone(failing.timer_kind)

    def test_queued_input_or_readable_pty_between_arm_and_fire_refuses_but_a_draft_never_does(self):
        # Review finding (b) + boundary, kept for real pending input: the
        # timer armed on an empty prompt, then queued operator input or a
        # readable PTY appeared before the fire.  The fire must recheck both
        # BEFORE the synchronous pass starts and refuse.  idle-is-idle
        # (2026-12-11): a draft in the input box is NOT pending input -- the
        # gate no longer refuses on the screen classification.
        import types
        patches=[
            {"mailcortex_input_dirty":True},
            {"selector":types.SimpleNamespace(select=lambda timeout:[("master",)])},
        ]
        for patch in patches:
            owner=self.owner()
            owner.offline_compact_stage=None
            owner.pid=os.getpid()
            owner.usage_limit_until=None
            owner.cache_idle_seconds=3300
            owner.transcript_gate_active=lambda:False
            owner.offline_compact_ceiling=70000
            owner._offline_compact_trigger=lambda manual=False:(True,"size-trigger")
            owner._offline_idle_age=lambda:10.0
            events=[]
            owner._guard_offline=lambda event,**kw:events.append(event)
            with tempfile.TemporaryDirectory() as tmp:
                source=Path(tmp)/"transcript.jsonl";source.write_text("{}\n")
                owner._offline_transcript_path=lambda:source
                # Arm first on an empty prompt, THEN the queued input or
                # readable PTY appears between arm and fire.
                self.assertTrue(self.mod.schedule_size_compaction(owner),patch)
                for key,value in patch.items(): setattr(owner,key,value)
                outcome,reason=self.warm.Supervisor._offline_compact_attempt(owner)
            self.assertEqual((outcome,reason),("refused","pending-input-or-pty"),patch)
            self.assertNotIn("start",events,patch)
        # A draft between arm and fire does not refuse the pass: the input
        # gate stays quiet with a dirty prompt box.
        owner=self.owner()
        owner.screen_classifier=types.SimpleNamespace(prompt_input_state=lambda:"dirty")
        self.assertTrue(self.mod.owner_input_quiet(owner))


class ContextFullCompactionTests(AlarmLeakGuard):
    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_context_full")
        cls.mod = cls.warm._compaction_settings_module()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def append_prompt_too_long(self, obj, key):
        user = {"type": "user", "uuid": "u-" + key, "parentUuid": None,
                "sessionId": SESSION,
                "message": {"role": "user", "content": "a message that could not be sent"}}
        error = {"type": "assistant", "uuid": key, "parentUuid": "u-" + key,
                 "sessionId": SESSION, "isApiErrorMessage": True,
                 "error": "invalid_request",
                 "timestamp": "2026-12-26T05:25:00.000Z",
                 "message": {"model": "<synthetic>", "role": "assistant",
                             "content": [{"type": "text", "text": "Prompt is too long"}]}}
        with obj.transcript_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(user) + "\n" + json.dumps(error) + "\n")

    def test_prompt_too_long_folds_at_next_quiet_moment_once_per_record(self):
        harness = Harness(self.warm, self.tmp / "h0", mode="deterministic", tokens=100)
        self.harnesses.append(harness)
        obj = harness.obj
        obj.current_context_window_tokens = None
        obj.cache_idle_seconds = 3300
        obj.last_normal_stop = None
        obj.completed_turn_epoch = 0
        obj.dirty = False
        obj.turn_open = False
        obj.status = "idle"
        self.append_prompt_too_long(obj, "cf-1")
        self.assertTrue(obj._context_full_pending())
        self.assertEqual(self.warm.Supervisor._offline_compact_trigger(obj),
                         (True, "context-full"))
        # Never during an open turn, even at full context.
        obj.turn_open = True
        self.assertFalse(self.mod.schedule_size_compaction(obj))
        obj.turn_open = False
        self.assertTrue(self.mod.schedule_size_compaction(obj))
        self.assertIsNotNone(obj.timer_deadline)
        attempts = []
        obj._offline_compact_attempt = lambda manual=False: (
            attempts.append(1), ("landed", None))[1]
        generation = obj.timer_generation
        obj.timer_deadline = None
        obj.timer_kind = None
        self.assertTrue(obj.attempt(expected_generation=generation,
                                    command="/compact", purpose="compact"))
        self.assertEqual(len(attempts), 1)
        self.assertFalse(obj._context_full_pending())
        obj.timer_deadline = None
        obj.timer_kind = None
        self.assertFalse(self.mod.schedule_size_compaction(obj))
        self.assertTrue((Path(obj.state_root) / "context-full").is_dir())
        self.assertTrue(list((Path(obj.state_root) / "context-full").glob("*.json")))
        # A new Prompt-too-long record gets its own single fold.
        self.append_prompt_too_long(obj, "cf-2")
        self.assertTrue(obj._context_full_pending())
        self.assertTrue(self.mod.schedule_size_compaction(obj))


class _ContextFullReplayStop(Exception):
    pass


class ContextFullRecordEndsTurnTests(AlarmLeakGuard):
    """R-0419/R-0433: the newest Prompt-is-too-long record ends its own turn.

    The real Supervisor runs on a made-up clock: a normal Stop ends the first
    turn, a prompt opens the next, its tool calls complete, the synthetic
    record arrives and no Stop follows.  The fold must start within seconds of
    quiet, never at the 30-minute busy backstop; further prompts that get the
    same answer each get their own single fold.  The record only ends a turn
    while newest, tool-closed and nobody typing; R-0070 keeps background
    agents from delaying it.
    """

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_context_full_turn_end")
        cls.module = cls.warm._offline_compact_module()
        cls.mod = cls.warm._compaction_settings_module()

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def make_harness(self, **kwargs):
        harness = Harness(self.warm, self.tmp / f"h{len(self.harnesses)}",
                          mode="deterministic", tokens=kwargs.pop("tokens", 100_000), **kwargs)
        self.harnesses.append(harness)
        obj = harness.obj
        obj.current_context_window_tokens = None
        obj.current_model = "claude-test"
        obj.status = "idle"
        obj.turn_open = False
        obj.activity_only_active = False
        obj.dirty = True
        obj.completed_turn_epoch = 15
        obj.last_normal_stop = None
        obj.last_local_input = None
        obj.last_lifecycle_activity = None
        obj.transcript_quiescence_deadline = None
        obj.transcript_quiescence_at = None
        obj.timer_deadline = None
        obj.timer_kind = None
        obj.timer_generation = 0
        obj.offline_compact_stage = None
        obj.offline_refusal_recheck_count = 0
        obj.offline_refusal_reasons = []
        obj.offline_stall_due_at = None
        obj.offline_retry_timer = False
        obj.offline_retry_armed_at = None
        obj.offline_retry_armed_epoch = None
        obj.offline_compact_retry_count = 0
        obj.lifecycle_health = "wired"
        obj.lifecycle_deadline = 0.0
        obj.pid = os.getpid()
        obj.hold_timer = None
        obj.dialog_timer = None
        obj.status_snapshot_epoch = None
        obj.status_snapshot_error_epoch = None
        obj.cache_profile = "long"
        obj.cache_profile_requested = "long"
        obj.cache_idle_seconds = 3300
        obj.cache_ttl_seconds = 3600
        obj.cache_policy = {"mode": "test"}
        obj.screen_state = "idle"
        obj.screen_classifier = type("EmptyPrompt", (), {
            "prompt_input_state": lambda _: "empty",
            "prompt_draft_text": lambda _: None,
            "_visible_text": lambda _: "",
        })()
        obj.watched_servers = ()
        obj.channel_specs = ()
        obj.recovery_pending = False
        obj.recovery_awaiting = False
        obj.recovery_command_inflight = False
        obj.recovery_expected_stop = False
        obj.recovery_ignore_next_stop = False
        obj.development_channel_accept_deadline = None
        obj.shutdown_requested = False
        obj.preservation_state = None
        obj.main_idle_checkpoint = None
        obj.decider_compact_hold_until = None
        obj._read_snapshot = lambda: ({}, None)
        obj._refresh_cache_policy_for_action = (
            self.warm.Supervisor._refresh_cache_policy_for_action.__get__(obj))
        obj._idle_window_open = self.warm.Supervisor._idle_window_open.__get__(obj)
        obj.next_busy_backstop_check = float("inf")
        obj.next_hold_gate_poll = float("inf")
        obj.next_debug_bound = float("inf")
        obj.next_transcript_poll = float("inf")
        clock = [1_700_000_000.0]
        attempts = []
        obj.offline_compact_attempts = attempts
        obj._warm_clock = clock

        def offline_attempt(manual=False):
            attempts.append(clock[0])
            return ("landed", None)

        obj._offline_compact_attempt = offline_attempt
        obj._stop_child_for_relaunch = lambda: True
        obj._check_channel_attach = lambda: None
        obj._expire_development_channel_acceptance = lambda: None
        obj._check_lifecycle_hooks = lambda: None
        obj._check_starting_stall = lambda: None
        obj._flush_input_classifier = lambda: None
        obj._ensure_control_socket = lambda: None
        obj._cleanup_terminal_modes = lambda: None
        obj._restore_terminal = lambda: None
        obj.cleanup = lambda: None
        obj.launch = lambda: None
        obj._child_has_exited = lambda: False
        obj.herdr = types.SimpleNamespace(
            heartbeat=lambda *a, **k: None, release=lambda *a, **k: None,
            state=lambda: {}, agent="")
        obj.preservation_federation = types.SimpleNamespace(
            poll=lambda: None, next_poll=None, bridge_thread=None,
            state=lambda: {})
        return harness

    def append_records(self, obj, records):
        with obj.transcript_path.open("a", encoding="utf-8") as stream:
            for record in records:
                stream.write(json.dumps(record) + "\n")

    def prompt_too_long(self, key, text="Prompt is too long", **over):
        record = {
            "type": "assistant", "uuid": key, "parentUuid": "u-" + key,
            "sessionId": SESSION, "isApiErrorMessage": True,
            "error": "invalid_request",
            "timestamp": "2026-12-26T05:25:00.000Z",
            "message": {"model": "<synthetic>", "role": "assistant",
                        "content": [{"type": "text", "text": text}]},
        }
        record.update(over)
        return record

    def user_prompt(self, key, text="a message that could not be sent"):
        return {"type": "user", "uuid": "u-" + key, "parentUuid": None,
                "sessionId": SESSION,
                "message": {"role": "user", "content": text}}

    def tool_use(self, key):
        return {"type": "assistant", "uuid": "tu-" + key, "parentUuid": "u-" + key,
                "sessionId": SESSION,
                "message": {"role": "assistant", "id": "msg-" + key,
                            "content": [{"type": "tool_use", "id": "toolu-" + key,
                                         "name": "Bash", "input": {}}]}}

    def tool_result(self, key):
        return {"type": "user", "uuid": "tr-" + key, "parentUuid": "tu-" + key,
                "sessionId": SESSION,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu-" + key,
                     "content": "ok"}]}}

    def replay_selector(self, clock, events, end):
        class Selector:
            def register(self, fileobj, events, data=None):
                return types.SimpleNamespace(data=data)

            def unregister(self, fileobj):
                return None

            def close(self):
                return None

            def select(self, timeout=None):
                if clock[0] >= end:
                    raise _ContextFullReplayStop()
                step = 0.05
                if timeout is not None and timeout > 0:
                    step = min(0.5, max(0.05, timeout))
                target = clock[0] + step
                if events:
                    target = min(target, events[0][0])
                clock[0] = max(clock[0] + 0.0001, target)
                while events and events[0][0] <= clock[0]:
                    _at, fire = events.pop(0)
                    fire()
                return []
        return Selector()

    def test_real_supervisor_folds_within_seconds_and_each_prompt_gets_one_fold(self):
        harness = self.make_harness()
        obj = harness.obj
        clock = obj._warm_clock
        base = clock[0]
        events = []

        def at(offset, fn):
            events.append((base + offset, fn))

        def event(name):
            def fire():
                message = {"kind": "event", "channel": obj.channel,
                           "event": name, "session_id": SESSION}
                if name == "stop":
                    message["stop_hook_active"] = False
                reply = obj._handle_event(message)
                self.assertTrue(reply.get("ok"), reply)
            return fire

        def append_and_tail(records):
            self.append_records(obj, records)
            obj._record_transcript_activity()

        first_record_at = base + 138.0
        second_record_at = base + 219.0
        at(0, event("stop"))
        at(90, event("user-prompt-submit"))
        at(91, lambda: append_and_tail([self.user_prompt("cf-1"),
                                        self.tool_use("cf-1")]))
        at(92, lambda: append_and_tail([self.tool_result("cf-1")]))
        at(138, lambda: append_and_tail([self.prompt_too_long("cf-1")]))
        at(218, event("user-prompt-submit"))
        at(219, lambda: append_and_tail([
            self.user_prompt("cf-2"), self.prompt_too_long("cf-2")]))
        events.sort(key=lambda item: item[0])

        def now():
            return clock[0]

        obj.selector = self.replay_selector(clock, events, base + 260.0)
        with mock.patch.object(self.warm, "now", now), \
                mock.patch.object(self.warm, "monotonic", now), \
                mock.patch.object(time, "time", now), \
                mock.patch.object(self.warm, "CACHE_WINDOW_COMPACT_SECONDS", 3300), \
                mock.patch.object(self.warm, "measured_cache_window",
                                  return_value=(3300, 3600, {"mode": "test"})), \
                mock.patch.object(self.warm, "TRANSCRIPT_QUIESCENCE_SECONDS", 0.75), \
                mock.patch.object(self.warm, "NATIVE_COMPACTION_FALLBACK", True):
            try:
                obj.run()
            except _ContextFullReplayStop:
                pass

        attempts = obj.offline_compact_attempts
        self.assertEqual(len(attempts), 2, obj.guard.events)
        for attempt, record_at in zip(attempts, (first_record_at, second_record_at)):
            self.assertGreaterEqual(attempt, record_at)
            self.assertLess(attempt - record_at, 5.0)
        self.assertNotIn("busy-backstop", obj.guard.names())
        ended = [f.get("reason") for f in obj.guard.find("offline-compact:turn-ended")]
        self.assertGreaterEqual(ended.count("prompt-too-long-record"), 2)
        self.assertEqual(obj.completed_turn_epoch, 16)

    def test_prompt_too_long_catches_84_85_and_100_percent_inside_a_long_turn(self):
        warm = self.warm
        for window in (200_000, 1_000_000):
            for percent in (84, 85, 100):
                with self.subTest(window=window, percent=percent):
                    tokens = window * percent // 100
                    harness = self.make_harness(tokens=tokens)
                    obj = harness.obj
                    clock = obj._warm_clock
                    obj.current_context_window_tokens = window
                    obj.status = "active"
                    obj.turn_open = True
                    obj.last_normal_stop = clock[0] - 10.0
                    obj.transcript_inode = obj.transcript_path.stat().st_ino
                    obj.transcript_offset = obj.transcript_path.stat().st_size
                    obj.transcript_partial = b""
                    key = "cf-%d-%d" % (window, percent)
                    self.append_records(
                        obj, [self.user_prompt(key), self.prompt_too_long(key)])
                    with mock.patch.object(warm, "now", lambda: clock[0]), \
                            mock.patch.object(time, "time", lambda: clock[0]):
                        obj._tail_transcript()
                    # The synthetic record itself ends the long turn; the
                    # size trigger below 85% at 84% would never mount a Stop.
                    self.assertFalse(obj.turn_open)
                    self.assertEqual(obj.status, "idle")
                    self.assertIn("prompt-too-long-record", [
                        f.get("reason") for f in obj.guard.find("offline-compact:turn-ended")])
                    self.assertTrue(obj._context_full_pending())
                    self.assertEqual(self.mod.size_due(obj), percent >= 85)
                    self.assertEqual(
                        warm.Supervisor._offline_compact_trigger(obj),
                        (True, "context-full"))
                    with mock.patch.object(warm, "now", lambda: clock[0]), \
                            mock.patch.object(time, "time", lambda: clock[0]):
                        clock[0] += 1.0
                        obj._complete_transcript_quiescence()
                        self.assertTrue(self.mod.schedule_size_compaction(obj))
                        self.assertEqual(obj.timer_kind, "compact")
                        self.assertEqual(
                            len(obj.guard.find("offline-compact:context-full-armed")), 1)
                        self.assertEqual(obj.guard.find("offline-compact:size-armed"), [])
                        generation = obj.timer_generation
                        obj.timer_deadline = None
                        obj.timer_kind = None
                        self.assertTrue(obj.attempt(
                            expected_generation=generation,
                            command="/compact", purpose="compact"))
                    self.assertEqual(len(obj.offline_compact_attempts), 1)
                    self.assertFalse(obj._context_full_pending())

    def test_record_ends_turn_only_when_newest_clean_not_another_error_or_quoted(self):
        warm = self.warm
        cases = []
        # A record that is not the newest main record never ends the turn.
        cases.append(("not-newest", [
            self.user_prompt("n1"), self.prompt_too_long("n1"),
            {"type": "assistant", "uuid": "answer-n1", "parentUuid": "n1",
             "sessionId": SESSION,
             "message": {"model": "claude-test", "role": "assistant",
                         "content": [{"type": "text", "text": "done"}]}}]))
        cases.append(("not-newest-user", [
            self.prompt_too_long("n2"), self.user_prompt("n2b")]))
        # Another synthetic API error is not a full-context record.
        cases.append(("other-api-error", [
            self.user_prompt("e1"),
            self.prompt_too_long("e1", text="API Error: 500 overloaded")]))
        # Words in an ordinary answer never count.
        cases.append(("ordinary-answer", [
            self.user_prompt("w1"),
            {"type": "assistant", "uuid": "w1", "parentUuid": "u-w1",
             "sessionId": SESSION,
             "message": {"model": "claude-test", "role": "assistant",
                         "content": [{"type": "text", "text": "Prompt is too long"}]}}]))
        # A quoted text in a user message never counts either.
        cases.append(("quoted-text", [
            self.user_prompt("q1", "They said: 'Prompt is too long'"),
            {"type": "assistant", "uuid": "q1", "parentUuid": "u-q1",
             "sessionId": SESSION,
             "message": {"model": "claude-test", "role": "assistant",
                         "content": [{"type": "text", "text": "noted"}]}}]))
        for name, records in cases:
            with self.subTest(case=name):
                harness = self.make_harness()
                obj = harness.obj
                clock = obj._warm_clock
                obj.status = "active"
                obj.turn_open = True
                obj.last_normal_stop = clock[0] - 500
                obj.transcript_inode = obj.transcript_path.stat().st_ino
                obj.transcript_offset = obj.transcript_path.stat().st_size
                obj.transcript_partial = b""
                self.append_records(obj, records)
                with mock.patch.object(warm, "now", lambda: clock[0]), \
                        mock.patch.object(time, "time", lambda: clock[0]):
                    obj._tail_transcript()
                self.assertTrue(obj.turn_open, name)
                self.assertEqual(obj.status, "active", name)
                self.assertNotIn("prompt-too-long-record", [
                    f.get("reason") for f in obj.guard.find("offline-compact:turn-ended")
                ], name)

    def test_open_tool_and_typing_block_turn_end_but_recent_sidechain_does_not(self):
        warm = self.warm
        # An unanswered tool call before the record keeps the turn open.
        harness = self.make_harness()
        obj = harness.obj
        clock = obj._warm_clock
        obj.status = "active"
        obj.turn_open = True
        obj.last_normal_stop = clock[0] - 500
        obj.transcript_inode = obj.transcript_path.stat().st_ino
        obj.transcript_offset = obj.transcript_path.stat().st_size
        obj.transcript_partial = b""
        self.append_records(obj, [self.user_prompt("o1"), self.tool_use("o1"),
                                  self.prompt_too_long("o1")])
        with mock.patch.object(warm, "now", lambda: clock[0]), \
                mock.patch.object(time, "time", lambda: clock[0]):
            obj._tail_transcript()
            self.assertTrue(obj.turn_open)
            self.assertTrue(obj._context_full_pending())

        # R-0070: a recent subagent sidechain write never blocks the turn end;
        # only an unanswered main-transcript tool call does.  A background
        # agent writing therefore cannot delay a full seat.
        harness = self.make_harness()
        obj = harness.obj
        clock = obj._warm_clock
        obj.status = "active"
        obj.turn_open = True
        obj.last_normal_stop = clock[0] - 500
        obj.transcript_inode = obj.transcript_path.stat().st_ino
        obj.transcript_offset = obj.transcript_path.stat().st_size
        obj.transcript_partial = b""
        side = obj.transcript_path.with_suffix("") / "subagents"
        side.mkdir(parents=True, exist_ok=True)
        agent_file = side / "agent-test.jsonl"
        agent_file.write_text("{}\n", encoding="utf-8")
        os.utime(agent_file, (clock[0], clock[0]))
        self.append_records(obj, [self.user_prompt("s1"), self.prompt_too_long("s1")])
        with mock.patch.object(warm, "now", lambda: clock[0]), \
                mock.patch.object(time, "time", lambda: clock[0]):
            obj._tail_transcript()
            self.assertFalse(obj.turn_open)
            self.assertEqual(obj.status, "idle")
            self.assertIn("prompt-too-long-record", [
                f.get("reason") for f in obj.guard.find("offline-compact:turn-ended")])

        # Someone typing blocks it only while the input is fresh.
        harness = self.make_harness()
        obj = harness.obj
        clock = obj._warm_clock
        obj.status = "active"
        obj.turn_open = True
        obj.last_normal_stop = clock[0] - 500
        obj.last_local_input = clock[0]
        obj.transcript_inode = obj.transcript_path.stat().st_ino
        obj.transcript_offset = obj.transcript_path.stat().st_size
        obj.transcript_partial = b""
        self.append_records(obj, [self.user_prompt("t1"), self.prompt_too_long("t1")])
        with mock.patch.object(warm, "now", lambda: clock[0]), \
                mock.patch.object(time, "time", lambda: clock[0]):
            obj._tail_transcript()
            self.assertTrue(obj.turn_open)
            self.assertTrue(obj._context_full_pending())
            clock[0] += warm.CONTEXT_FULL_TYPING_QUIET_SECONDS + 0.5
            self.assertTrue(obj._context_full_pending())
            self.assertFalse(obj.turn_open)
            self.assertEqual(obj.status, "idle")

    def test_failed_fold_retries_are_bounded_and_a_done_fold_never_loops(self):
        warm = self.warm
        harness = self.make_harness()
        obj = harness.obj
        clock = obj._warm_clock
        obj.status = "active"
        obj.turn_open = True
        obj.last_normal_stop = clock[0] - 100
        obj.transcript_inode = obj.transcript_path.stat().st_ino
        obj.transcript_offset = obj.transcript_path.stat().st_size
        obj.transcript_partial = b""
        modes = ["failed", "failed", "failed"]
        calls = []

        def offline_attempt(manual=False):
            calls.append(clock[0])
            mode = modes[min(len(calls) - 1, len(modes) - 1)]
            return (mode, "test" if mode == "failed" else None)

        obj._offline_compact_attempt = offline_attempt
        self.append_records(obj, [self.user_prompt("f1"), self.prompt_too_long("f1")])
        with mock.patch.object(warm, "now", lambda: clock[0]), \
                mock.patch.object(time, "time", lambda: clock[0]), \
                mock.patch.object(warm, "CACHE_WINDOW_COMPACT_SECONDS", 3300), \
                mock.patch.object(warm, "measured_cache_window",
                                  return_value=(3300, 3600, {"mode": "test"})):
            obj._tail_transcript()
            self.assertFalse(obj.turn_open)
            clock[0] += 1.0
            obj._complete_transcript_quiescence()
            self.assertTrue(self.mod.schedule_size_compaction(obj))
            for index, delay in enumerate((60.0, 600.0), start=1):
                generation = obj.timer_generation
                due = obj.timer_deadline
                obj.timer_deadline = None
                obj.timer_kind = None
                clock[0] = due
                self.assertFalse(obj.attempt(generation))
                self.assertEqual(obj.offline_compact_retry_count, index)
                self.assertEqual(len(calls), index)
                self.assertTrue(obj._context_full_pending())
                self.assertIsNotNone(obj.timer_deadline)
                self.assertLessEqual(obj.timer_deadline - clock[0], delay + 0.1)
            generation = obj.timer_generation
            due = obj.timer_deadline
            obj.timer_deadline = None
            obj.timer_kind = None
            clock[0] = due
            self.assertFalse(obj.attempt(generation))
            self.assertEqual(obj.offline_compact_retry_count, 2)
            self.assertEqual(len(calls), 3)
            self.assertIsNone(obj.timer_deadline)
            self.assertFalse(self.mod.schedule_size_compaction(obj))

        # A landed fold consumes its record once; the same newest record on
        # the folded seat never starts another pass.
        harness = self.make_harness()
        obj = harness.obj
        clock = obj._warm_clock
        obj.status = "active"
        obj.turn_open = True
        obj.last_normal_stop = clock[0] - 100
        obj.transcript_inode = obj.transcript_path.stat().st_ino
        obj.transcript_offset = obj.transcript_path.stat().st_size
        obj.transcript_partial = b""
        calls = []

        def landed(manual=False):
            calls.append(clock[0])
            return ("landed", None)

        obj._offline_compact_attempt = landed
        self.append_records(obj, [self.user_prompt("d1"), self.prompt_too_long("d1")])
        with mock.patch.object(warm, "now", lambda: clock[0]), \
                mock.patch.object(time, "time", lambda: clock[0]), \
                mock.patch.object(warm, "CACHE_WINDOW_COMPACT_SECONDS", 3300), \
                mock.patch.object(warm, "measured_cache_window",
                                  return_value=(3300, 3600, {"mode": "test"})):
            obj._tail_transcript()
            self.assertFalse(obj.turn_open)
            clock[0] += 1.0
            obj._complete_transcript_quiescence()
            self.assertTrue(self.mod.schedule_size_compaction(obj))
            generation = obj.timer_generation
            obj.timer_deadline = None
            obj.timer_kind = None
            self.assertTrue(obj.attempt(generation))
            self.assertEqual(len(calls), 1)
            self.assertFalse(obj._context_full_pending())
            self.assertIsNone(obj.timer_deadline)
            self.assertFalse(self.mod.schedule_size_compaction(obj))
            self.assertFalse(self.mod.schedule_size_compaction(obj))
            self.assertEqual(len(calls), 1)

    def test_prompt_arriving_between_record_and_fold_is_carried_once_not_resent(self):
        harness = Harness(self.warm, self.tmp / "pf", mode="deterministic", tokens=300_000)
        self.harnesses.append(harness)
        obj = harness.obj
        obj.current_context_window_tokens = None
        obj.cache_idle_seconds = 3300
        obj.status = "active"
        obj.turn_open = True
        obj.last_normal_stop = time.time() - 100
        obj.transcript_inode = obj.transcript_path.stat().st_ino
        obj.transcript_offset = obj.transcript_path.stat().st_size
        obj.transcript_partial = b""
        previous = harness.rows[-1]["uuid"]
        first_user = {"type": "user", "uuid": "u-before", "parentUuid": previous,
                      "sessionId": SESSION,
                      "message": {"role": "user", "content": "first prompt"}}
        error = self.prompt_too_long("cf-turn", text="Prompt is too long")
        error["parentUuid"] = first_user["uuid"]
        self.append_records(obj, [first_user, error])
        self.assertTrue(obj._context_full_pending())
        self.assertFalse(obj.turn_open)
        self.assertEqual(obj.status, "idle")
        # The prompt lands after the record and before the fold runs.
        arriving = {"type": "user", "uuid": "arriving-prompt", "parentUuid": error["uuid"],
                    "sessionId": SESSION,
                    "message": {"role": "user", "content": [
                        {"type": "text",
                         "text": "prompt that arrived between the record and the fold"}]}}
        self.append_records(obj, [arriving])
        self.assertTrue(obj._context_full_pending())
        obj.transcript_quiescence_deadline = None
        self.assertTrue(self.mod.schedule_size_compaction(obj))
        generation = obj.timer_generation
        obj.timer_deadline = None
        obj.timer_kind = None
        self.assertTrue(obj.attempt(generation))
        installed = harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        records = [json.loads(line) for line in installed[0].read_text(encoding="utf-8").splitlines()
                   if line.strip()]
        carried = [record for record in records if record.get("uuid") == "arriving-prompt"]
        self.assertEqual(len(carried), 1)
        self.assertEqual(
            carried[0]["message"]["content"][0]["text"],
            "prompt that arrived between the record and the fold")
        self.assertEqual(read_written(harness.read_fd), b"")
        self.assertNotIn("injection-attempted", obj.guard.names())


class Round7IdleNeverSilentlySkippedTests(AlarmLeakGuard):
    """Round 7 (Telegram 11235): a refused idle compaction re-checks until it
    runs; hold-denied and background work never wedge the seat active; a seat
    armed and due but unrun past OFFLINE_STALL_SECONDS raises one alert."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_round7")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def harness(self, **kwargs) -> Harness:
        harness = Harness(self.warm, self.tmp, **kwargs)
        self.harnesses.append(harness)
        return harness

    def test_hold_denied_turn_end_leaves_status_idle_and_arms_the_next_timer(self):
        # The measured failure (Auryn, 29 Nov): a turn ended by a timed-out
        # approval fires no Stop; the seat must still return to idle and arm.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "active"
        obj.turn_open = True  # the denied turn's prompt-submit
        obj.cache_idle_seconds = 60
        obj.last_normal_stop = time.time() - 100
        obj._mark_turn_ended("hold-denied")
        self.assertEqual(obj.status, "idle")
        self.assertFalse(obj.turn_open)
        self.assertFalse(obj.activity_only_active)
        self.assertIn("offline-compact:turn-ended", obj.guard.names())
        self.assertIsNotNone(obj.transcript_quiescence_deadline)
        # the normal quiescence path arms the next timer
        obj._complete_transcript_quiescence()
        self.assertIsNotNone(obj.timer_deadline)
        self.assertEqual(obj.timer_kind, "compact")
        self.assertIn("armed", obj.guard.names())

    def test_live_background_bash_child_does_not_block_the_run(self):
        # A background shell in the child's process tree (and the Notification
        # that reports it) must not keep the seat active for compaction; the
        # relaunch records it in the guard log and the handover note.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: child.poll() is None and child.kill())
        try:
            obj.pid = os.getpid()  # the sleep runs as a descendant of it
            obj.status = "active"
            obj.activity_only_active = True  # only a background Notification
            obj.turn_open = False
            obj.cache_idle_seconds = 60
            obj.last_normal_stop = time.time() - 100  # cold cache: due
            self.assertTrue(obj.attempt(obj.timer_generation))
            tasks = obj.guard.find("offline-compact:background-tasks")
            self.assertEqual(len(tasks), 1, obj.guard.events)
            named = tasks[0]["tasks"]
            self.assertTrue(any("sleep" in item["command"] for item in named), named)
            self.assertEqual(tasks[0]["count"], len(named))
            relaunched = obj.guard.find("offline-compact:relaunched")
            self.assertEqual(len(relaunched), 1)
            self.assertEqual(relaunched[0]["background_tasks"], named)
            notes = list((self.tmp / "state").rglob("handover.json"))
            self.assertEqual(len(notes), 1)
            note = json.loads(notes[0].read_text(encoding="utf-8"))
            self.assertEqual(note["ended_by"], "offline-compaction-relaunch")
            self.assertEqual(note["tasks"], named)
            self.assertEqual(len(obj.launches), 1)
            self.assertEqual(read_written(harness.read_fd), b"")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_session_active_refusal_rechecks_and_runs_once_idle(self):
        # A fired timer refused with session-active is never terminal: it
        # re-checks (each reason logged once) and runs once the turn ends.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "active"
        obj.turn_open = True  # a genuinely open turn
        obj.cache_idle_seconds = 60
        obj.last_normal_stop = time.time() - 100  # cold: due
        self.assertFalse(obj.attempt(obj.timer_generation))
        refused = obj.guard.find("offline-compact:refused")
        self.assertEqual([r["reason"] for r in refused], ["session-active"])
        self.assertEqual(obj.offline_refusal_recheck_count, 1)
        self.assertIsNotNone(obj.timer_deadline)
        self.assertEqual(obj.timer_kind, "compact")
        rearmed = [f for e, f in obj.guard.events if e == "rearmed"]
        self.assertTrue(rearmed and rearmed[-1]["reason"].startswith("offline-compact-recheck:"))
        # the re-check fires (the run loop clears the one-shot timer first) and
        # is refused again: the same reason is NOT logged twice
        obj.timer_deadline = None
        obj.timer_kind = None
        self.assertFalse(obj.attempt(obj.timer_generation))
        refused = obj.guard.find("offline-compact:refused")
        self.assertEqual([r["reason"] for r in refused], ["session-active"])
        self.assertEqual(obj.offline_refusal_recheck_count, 2)
        # the turn ends (Stop boundary / hold-denied): the re-check now runs
        obj.status = "idle"
        obj.turn_open = False
        obj.timer_deadline = None
        obj.timer_kind = None
        self.assertTrue(obj.attempt(obj.timer_generation))
        self.assertIn("offline-compact:relaunched", obj.guard.names())
        self.assertEqual(len(harness.installed_sessions()), 1)
        self.assertEqual(read_written(harness.read_fd), b"")

    def test_due_main_idle_still_refuses_pending_input_then_rechecks(self):
        # Pressure never overrides input safety after the main idle wait.
        harness = self.harness(mode="deterministic", tokens=170_000)
        obj = harness.obj
        obj.current_context_window_tokens = 200_000  # 85% = 170_000
        obj.cache_idle_seconds = 3300  # warm cache: only the size trigger is due
        obj.last_normal_stop = time.time() - 100
        obj.mailcortex_input_dirty = True  # queued input refuses the pass
        self.assertFalse(obj.attempt(obj.timer_generation))
        refused = obj.guard.find("offline-compact:refused")
        self.assertEqual([r["reason"] for r in refused], ["pending-input-or-pty"])
        self.assertEqual(obj.offline_refusal_recheck_count, 1)
        self.assertIsNotNone(obj.timer_deadline)
        self.assertEqual(obj.timer_kind, "compact")
        # the re-check fires with the input gone: the size trigger runs
        obj.mailcortex_input_dirty = False
        obj.timer_deadline = None
        obj.timer_kind = None
        self.assertTrue(obj.attempt(obj.timer_generation))
        trigger = obj.guard.find("offline-compact:trigger")[-1]
        self.assertTrue(trigger["due"])
        self.assertEqual(trigger["trigger"], "cache-cold")
        self.assertEqual(len(harness.installed_sessions()), 1)
        self.assertEqual(read_written(harness.read_fd), b"")

    def test_stalled_alarm_fires_once(self):
        # Armed and due but unrun past OFFLINE_STALL_SECONDS: exactly one
        # offline-compact:stalled operator alert, with the last refusal reason.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        self.assertIn("offline-compact:stalled", self.warm.OPERATOR_ALERT_EVENTS)
        obj.offline_stall_due_at = time.time() - self.warm.OFFLINE_STALL_SECONDS - 30
        obj.last_gate_rejection_reason = "session-active"
        obj.offline_refusal_recheck_count = 3
        obj._check_offline_stall()
        stalled = obj.guard.find("offline-compact:stalled")
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["reason"], "session-active")
        self.assertEqual(stalled[0]["rechecks"], 3)
        self.assertGreater(stalled[0]["stalled_seconds"], self.warm.OFFLINE_STALL_SECONDS)
        # a second tick does not raise a second alarm
        obj._check_offline_stall()
        self.assertEqual(len(obj.guard.find("offline-compact:stalled")), 1)
        # a not-yet-stalled timer stays quiet
        obj.offline_stall_due_at = time.time() - 1
        obj._check_offline_stall()
        self.assertEqual(len(obj.guard.find("offline-compact:stalled")), 1)


class Round12BusyReadingsAndTimingTests(AlarmLeakGuard):
    """Round 12 (R-0070, R-0069): busy readings must be true -- a seat whose
    transcript has had no new turn record for TRANSCRIPT_TURN_QUIET_MINUTES
    cannot report active (Fable, 30 Nov: active for 13 h, never compacted),
    and a non-turn lifecycle signal no longer reports active either; idle
    offline compaction fires inside the cache window (CACHE_WINDOW_COMPACT_SECONDS,
    55 min default, env-overridable) and never defers for background work;
    the /exit dialog is answered by option number only when the pinned option
    TEXT is present (Bunta T3)."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_round12_busy")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def harness(self, **kwargs) -> Harness:
        harness = Harness(self.warm, self.tmp, **kwargs)
        self.harnesses.append(harness)
        return harness

    # -- 1. false busy (R-0070) ---------------------------------------------

    def test_stuck_active_clears_on_transcript_turn_quiescence(self):
        # The measured false busy (Fable, 30 Nov): active set by a signal
        # whose matching end never arrived; the transcript's last turn record
        # is far older than TRANSCRIPT_TURN_QUIET_MINUTES.  The backstop must
        # clear it and re-arm through the normal quiescence path.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "active"
        obj.turn_open = True
        obj.activity_only_active = False
        obj.transcript_path = harness.transcript
        obj.last_transcript_turn_at = (
            time.time() - (self.warm.TRANSCRIPT_TURN_QUIET_MINUTES * 60 + 120)
        )
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "idle")
        self.assertFalse(obj.turn_open)
        self.assertFalse(obj.activity_only_active)
        ended = [f for e, f in obj.guard.events if e == "offline-compact:turn-ended"]
        self.assertEqual([f["reason"] for f in ended], ["transcript-turn-quiet"])
        self.assertIn("busy-backstop", obj.guard.names())
        self.assertIsNotNone(obj.transcript_quiescence_deadline)
        obj._complete_transcript_quiescence()
        self.assertIsNotNone(obj.timer_deadline)
        self.assertEqual(obj.timer_kind, "compact")

    def test_recent_turn_record_keeps_the_seat_active(self):
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "active"
        obj.turn_open = True
        obj.transcript_path = harness.transcript
        obj.last_transcript_turn_at = time.time() - 60  # a turn record a minute ago
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "active")
        self.assertTrue(obj.turn_open)
        self.assertNotIn("busy-backstop", obj.guard.names())

    def _quiet_active(self, harness):
        obj = harness.obj
        obj.status = "active"
        obj.turn_open = True
        obj.activity_only_active = False
        obj.transcript_path = harness.transcript
        obj.last_transcript_turn_at = (
            time.time() - (self.warm.TRANSCRIPT_TURN_QUIET_MINUTES * 60 + 60)
        )
        return obj

    def test_open_tool_use_keeps_a_quiet_turn_active(self):
        # Round 14 (Bunta, round-12 review): a long tool call writes nothing
        # until its result arrives.  31 quiet minutes with the newest
        # assistant record holding an unanswered tool_use is a running turn.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = self._quiet_active(harness)
        with open(harness.transcript, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "assistant", "uuid": "open-tool", "sessionId": "s",
                "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "toolu_slow", "name": "Bash", "input": {}}]},
            }) + "\n")
            handle.write(json.dumps({
                "type": "call-started", "sessionId": SESSION, "name": "Bash",
                "input": {}, "toolUseId": "toolu_slow", "lastRowUuid": "open-tool",
                "promptUuid": "prompt", "timestamp": "2026-12-26T11:00:00.000Z",
            }) + "\n")
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "active")
        self.assertNotIn("busy-backstop", obj.guard.names())
        # The result arrives: the turn is no longer held open by the tool.
        with open(harness.transcript, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "user", "uuid": "tool-done", "sessionId": "s",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_slow", "content": "ok"}]},
            }) + "\n")
        self.assertFalse(self.warm.transcript_has_open_tool_use(Path(harness.transcript)))

    def test_parallel_tool_use_group_stays_open_when_one_sibling_lacks_result(self):
        harness = self.harness(mode="deterministic", tokens=300_000)
        with open(harness.transcript, "a", encoding="utf-8") as handle:
            for tool_id in ("toolu_old", "toolu_new"):
                handle.write(json.dumps({
                    "type": "assistant", "uuid": "assistant-" + tool_id,
                    "sessionId": "s",
                    "message": {
                        "role": "assistant", "id": "msg-parallel",
                        "content": [{"type": "tool_use", "id": tool_id,
                                     "name": "Bash", "input": {}}],
                    },
                }) + "\n")
            handle.write(json.dumps({
                "type": "user", "uuid": "result-new", "sessionId": "s",
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_new", "content": "ok"}
                ]},
            }) + "\n")
        self.assertTrue(self.warm.transcript_has_open_tool_use(Path(harness.transcript)))

    def test_subagent_sidechain_write_keeps_a_quiet_turn_active(self):
        # Round 14: a foreground subagent writes only to its own sidechain
        # file beside the main transcript; a recent write there is activity.
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = self._quiet_active(harness)
        side = Path(harness.transcript).with_suffix("") / "subagents"
        side.mkdir(parents=True, exist_ok=True)
        (side / "agent-test.jsonl").write_text("{}\n", encoding="utf-8")
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "active")
        self.assertNotIn("busy-backstop", obj.guard.names())
        # An old sidechain write no longer holds the seat: the backstop fires.
        old = time.time() - (self.warm.TRANSCRIPT_TURN_QUIET_MINUTES * 60 + 60)
        os.utime(side / "agent-test.jsonl", (old, old))
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "idle")
        self.assertIn("busy-backstop", obj.guard.names())

    def test_backstop_skips_compacting_and_unbound_transcript(self):
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "active"
        obj.compacting = True  # an in-flight compaction is genuinely running
        obj.transcript_path = harness.transcript
        obj.last_transcript_turn_at = time.time() - 10_000
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "active")
        obj.compacting = False
        obj.transcript_path = None  # no transcript: quiescence unprovable
        self.warm.Supervisor._busy_backstop(obj)
        self.assertEqual(obj.status, "active")
        self.assertNotIn("busy-backstop", obj.guard.names())

    def test_non_turn_lifecycle_signal_does_not_report_active(self):
        # A background Notification / stale herdr or telegram signal with no
        # open turn is activity, not a turn: the seat must not report active.
        warm = self.warm
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "idle"
        obj.turn_open = False
        obj._note_lifecycle_event = lambda: None
        obj._close_development_channel_acceptance = lambda *a: None
        obj._abort_recovery = lambda *a: None
        obj._defer_for_activity = lambda *a: None
        result = warm.Supervisor._handle_event(obj, {
            "kind": "event", "channel": obj.channel,
            "event": "session-activity", "session_id": SESSION,
        })
        self.assertTrue(result["ok"])
        self.assertEqual(obj.status, "idle")
        self.assertTrue(obj.activity_only_active)
        # with an open turn the same event still means a turn is running
        with tempfile.TemporaryDirectory() as tmp2:
            harness2 = Harness(self.warm, Path(tmp2), mode="deterministic", tokens=300_000)
            self.harnesses.append(harness2)
            obj2 = harness2.obj
            obj2.status = "idle"
            obj2.turn_open = True
            obj2._note_lifecycle_event = lambda: None
            obj2._close_development_channel_acceptance = lambda *a: None
            obj2._abort_recovery = lambda *a: None
            obj2._defer_for_activity = lambda *a: None
            result2 = warm.Supervisor._handle_event(obj2, {
                "kind": "event", "channel": obj2.channel,
                "event": "session-activity", "session_id": SESSION,
            })
            self.assertTrue(result2["ok"])
            self.assertEqual(obj2.status, "active")

    # -- 2. R-0070 timing ----------------------------------------------------

    def test_idle_deadline_is_capped_at_the_cache_window_constant(self):
        # R-0070: idle offline compaction fires inside the prompt-cache
        # window -- about CACHE_WINDOW_COMPACT_SECONDS (55 min default) after
        # the last turn ended -- even when the measured cache boundary is
        # later, and a smaller configured cap still wins.
        warm = self.warm
        harness = self.harness(mode="deterministic", tokens=300_000)
        obj = harness.obj
        obj.status = "idle"
        obj.dirty = True
        obj.compacting = False
        obj.recovery_pending = False
        obj.timer_deadline = None
        obj.transcript_quiescence_deadline = None
        obj.last_normal_stop = time.time() - 10
        obj.pid = os.getpid()
        policy = (10_000, 60_000, {"mode": "test", "reason": "test"})
        with mock.patch.object(warm, "measured_cache_window", return_value=policy):
            warm.Supervisor.arm(obj)
        self.assertEqual(obj.timer_kind, "compact")
        self.assertEqual(
            obj.timer_deadline - obj.last_normal_stop,
            min(10_000, warm.CACHE_WINDOW_COMPACT_SECONDS),
        )
        self.assertLessEqual(
            obj.timer_deadline - obj.last_normal_stop, 55 * 60
        )
        # the cap is a named constant: a smaller value wins (env-overridable
        # at import time, patched here)
        with mock.patch.object(warm, "CACHE_WINDOW_COMPACT_SECONDS", 120), \
             mock.patch.object(warm, "measured_cache_window", return_value=policy):
            obj.timer_deadline = None
            warm.Supervisor.arm(obj)
        self.assertEqual(obj.timer_deadline - obj.last_normal_stop, 120)

    # -- 3. T3: the /exit dialog is pinned by option TEXT ---------------------

    def _pane(self):
        import pty

        class PtyEnd:
            def __init__(self, fd):
                self.fd = fd

            def fileno(self):
                return self.fd

            def sendall(self, data):
                os.write(self.fd, data)

            def recv(self, size):
                return os.read(self.fd, size)

            def setblocking(self, value):
                os.set_blocking(self.fd, value)

            def settimeout(self, value):
                os.set_blocking(self.fd, value is not None)

            def close(self):
                os.close(self.fd)

        master, slave = pty.openpty()
        # Claude Code's TUI holds its tty raw, so it reads Enter as "\r". A
        # cooked slave would turn the supervisor's "\r" into "\n" (ICRNL), and
        # the tests would assert on the line discipline, not on what was sent.
        import tty
        tty.setraw(slave)
        pane, fake = PtyEnd(master), PtyEnd(slave)
        self.addCleanup(pane.close)
        self.addCleanup(fake.close)
        return pane, fake

    def _pane_owner(self, pane):
        import types
        warm = self.warm
        owner = types.SimpleNamespace(pid=os.getpid(), master_fd=pane.fileno())
        owner._exit_via_pty = types.MethodType(warm.Supervisor._exit_via_pty, owner)
        owner._pty_drain = types.MethodType(warm.Supervisor._pty_drain, owner)
        return owner

    def _read_pane(self, fake) -> bytes:
        fake.setblocking(False)
        written = b""
        try:
            while True:
                chunk = fake.recv(4096)
                if not chunk:
                    break
                written += chunk
        except BlockingIOError:
            pass
        return written

    def test_exit_dialog_with_pinned_text_is_answered_by_number(self):
        import threading
        warm = self.warm
        pane, fake = self._pane()
        owner = self._pane_owner(pane)
        dialog = (
            b"Background work is running \xe2\x80\xa6  "
            b"1. Exit and stop tasks  2. Move to background and exit  3. Stay"
        )

        def feed():
            try:
                fake.sendall(dialog)
            except OSError:
                pass

        thread = threading.Thread(target=feed)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        with mock.patch.object(warm, "OFFLINE_COMPACT_STOP_GRACE_SECONDS", 0.6):
            report = warm.Supervisor._exit_via_pty(owner, os.getpid())
        written = self._read_pane(fake)
        self.assertTrue(report["sent"])
        self.assertTrue(report["dialog"])
        self.assertTrue(report["text_matched"])
        self.assertEqual(report["choice"], "exit-and-stop-tasks")
        self.assertIn(b"/exit\r", written)
        self.assertIn(b"1\r", written)
        self.assertNotIn(b"2\r", written)

    def test_exit_dialog_with_unmatched_option_text_sends_nothing(self):
        # Bunta T3: the menu shows the marker but NOT the pinned
        # "Exit and stop tasks" text -- the option number cannot be trusted,
        # so nothing is answered.
        import threading
        warm = self.warm
        pane, fake = self._pane()
        owner = self._pane_owner(pane)
        dialog = (
            b"Background work is running \xe2\x80\xa6  "
            b"1. Terminate tasks  2. Move to background and exit  3. Stay"
        )

        def feed():
            try:
                fake.sendall(dialog)
            except OSError:
                pass

        thread = threading.Thread(target=feed)
        thread.start()
        self.addCleanup(thread.join, 2.0)
        with mock.patch.object(warm, "OFFLINE_COMPACT_STOP_GRACE_SECONDS", 0.6):
            report = warm.Supervisor._exit_via_pty(owner, os.getpid())
        written = self._read_pane(fake)
        self.assertTrue(report["sent"])
        self.assertTrue(report["dialog"])
        self.assertFalse(report["text_matched"])
        self.assertIsNone(report["choice"])
        self.assertIn(b"/exit\r", written)
        self.assertNotIn(b"1\r", written)
        self.assertNotIn(b"2\r", written)

    def test_text_mismatch_leaves_the_seat_running_with_one_alarm(self):
        # T3: on a text mismatch _stop_child_for_relaunch sends no signal,
        # leaves the seat running (returns False) and raises exactly ONE
        # exit-dialog:text-mismatch alarm (registered in OPERATOR_ALERT_EVENTS).
        import itertools
        import types
        warm = self.warm
        self.assertIn("exit-dialog:text-mismatch", warm.OPERATOR_ALERT_EVENTS)
        pane, fake = self._pane()
        events = []
        owner = types.SimpleNamespace(
            pid=os.getpid(), master_fd=pane.fileno(), child_status=None,
            child_tty=None, child_tty_device=None, last_exit_dialog=None,
            _guard_offline=lambda *a, **k: None,
            _guard_log=lambda event, **fields: events.append((event, fields)),
            _detach_master_fd=lambda: None,
        )
        owner._exit_via_pty = lambda pid: {
            "sent": True, "dialog": True, "choice": None, "text_matched": False,
        }
        ticks = itertools.count(0, 0.05)
        for _attempt in range(2):
            with mock.patch.object(warm, "child_alive", return_value=True), \
                 mock.patch.object(warm.os, "killpg") as killpg, \
                 mock.patch.object(warm.os, "waitpid", return_value=(0, 0)), \
                 mock.patch.object(warm, "monotonic", side_effect=lambda: next(ticks)):
                ok = warm.Supervisor._stop_child_for_relaunch(owner)
            self.assertFalse(ok)  # the seat is left running
            killpg.assert_not_called()
        mismatches = [f for e, f in events if e == "exit-dialog:text-mismatch"]
        self.assertEqual(len(mismatches), 1)  # ONE alarm, not one per attempt
        dialog_events = [f for e, f in events if e == "exit-dialog"]
        self.assertEqual(len(dialog_events), 2)
        self.assertFalse(dialog_events[0]["text_matched"])
        self.assertIsNone(owner.last_exit_dialog["choice"])


class TranscriptWatcherNeverVetoesAdoptionTests(AlarmLeakGuard):
    """Bunta 2026-12-04: saving the compacted copy into the watched folder must
    not veto the pass; every other pending selector event still does."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_watcher_veto")

    def _selector(self, *kinds):
        import types
        events = [(types.SimpleNamespace(data=kind), 1) for kind in kinds]
        return types.SimpleNamespace(select=lambda timeout=None: events)

    def test_only_the_inotify_watcher_is_ignored(self):
        settings = self.warm._compaction_settings_module()
        quiet = settings.selector_quiet_for_adoption
        self.assertTrue(quiet(None))
        self.assertTrue(quiet(self._selector()))
        self.assertTrue(quiet(self._selector("inotify")))
        for kind in ("stdin", "master", "server"):
            self.assertFalse(quiet(self._selector(kind)), kind)
            self.assertFalse(quiet(self._selector("inotify", kind)), kind)


class AppendedTailDuringPassTests(AlarmLeakGuard):
    """R-0070 (round 15): records that arrive mid-pass no longer void the pass.

    Bunta installed, verified and swapped three passes in one day, and every one
    died at source-or-input-changed-before-stop because new mail landed while
    the local pass ran.  When the copy is still a byte-exact prefix of the
    source the tail is carried; a modified prefix still abandons.
    """

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_appended_tail")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        self.harness = Harness(
            self.warm, self.tmp, mode="deterministic", usage_limit_until=time.time() + 600
        )
        self.addCleanup(self.harness.close)
        self.tail_rows = []

    def mutate_during_pass(self, mutate):
        """Run the real engine, then let the seat's mail land mid-pass."""
        real_compact = self.module.compact

        def compact_with_new_mail(source, out, archive, **kwargs):
            result = real_compact(source, out, archive, **kwargs)
            mutate(self.harness.transcript)
            return result

        self.module.compact = compact_with_new_mail
        self.addCleanup(lambda: setattr(self.module, "compact", real_compact))

    def append_mail(self, transcript):
        parent = self.harness.rows[-1]["uuid"]
        for index in range(3):
            uid = str(uuid.uuid4())
            row = {
                "type": "user" if index % 2 == 0 else "assistant",
                "uuid": uid,
                "parentUuid": parent,
                "sessionId": SESSION,
                "message": {
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": [{"type": "text", "text": "new mail %d " % index + "m" * 300}],
                },
            }
            parent = uid
            self.tail_rows.append(row)
        with transcript.open("a", encoding="utf-8") as handle:
            for row in self.tail_rows:
                handle.write(json.dumps(row) + "\n")

    def test_usage_receipt_appended_at_stop_is_archived_before_actual_launch(self):
        original_stop = self.harness.obj._stop_child_for_relaunch
        receipt = {"input_tokens": 999000, "cache_read_input_tokens": 900000}
        appended = {}
        def stop_with_final_receipt():
            source = self.harness.transcript
            rows = self.module.load_records(source)
            row = {"type": "assistant", "uuid": str(uuid.uuid4()),
                   "parentUuid": rows[-1]["uuid"], "sessionId": SESSION,
                   "message": {"role": "assistant", "content": "final receipt", "usage": receipt}}
            with source.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
            appended.update(row)
            return original_stop()
        self.harness.obj._stop_child_for_relaunch = stop_with_final_receipt
        self.assertTrue(self.harness.obj.attempt(command="/compact", purpose="compact"))
        installed = self.harness.installed_sessions()[0]
        final = self.module.load_records(installed)[-1]
        self.assertEqual(final["uuid"], appended["uuid"])
        self.assertEqual(final["_offline_compaction_usage"], receipt)
        self.assertNotIn("usage", final["message"])
        self.assertEqual(self.module.load_records(self.harness.transcript)[-1]["message"]["usage"], receipt)
        events = self.harness.obj.guard.find("offline-compact:usage-archived")
        self.assertEqual(events[-1]["late_receipts"], 1)

    def append_parallel_mail(self, transcript):
        parent = self.harness.rows[-1]["uuid"]
        assistant = {
            "type": "assistant",
            "uuid": str(uuid.uuid4()),
            "parentUuid": parent,
            "sessionId": SESSION,
            "message": {
                "role": "assistant",
                "id": "msg-busy-parallel",
                "content": [
                    {"type": "tool_use", "id": "toolu_busy_%d" % index,
                     "name": "Bash", "input": {"command": "busy-%d" % index}}
                    for index in range(3)
                ],
            },
        }
        results = [
            {
                "type": "user",
                "uuid": str(uuid.uuid4()),
                "parentUuid": assistant["uuid"],
                "sessionId": SESSION,
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_busy_%d" % index,
                                 "content": "busy-result-%d" % index}],
                },
            }
            for index in range(3)
        ]
        progress = {
            "type": "progress",
            "parentUuid": assistant["uuid"],
            "sessionId": SESSION,
            "data": {"status": "working"},
        }
        self.tail_rows = [assistant, *results, progress]
        with transcript.open("a", encoding="utf-8") as handle:
            for row in self.tail_rows:
                handle.write(json.dumps(row) + "\n")

    def test_appended_records_install_with_the_tail_byte_exact_and_a_valid_chain(self):
        self.mutate_during_pass(self.append_mail)
        self.assertTrue(self.harness.obj.attempt(command="/compact", purpose="compact"))
        installed = self.harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        new_session = installed[0].stem
        records = [
            json.loads(line) for line in installed[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), len(self.harness.rows) + 3)
        for actual, expected in zip(records[-3:], self.tail_rows):
            self.assertEqual(actual["uuid"], expected["uuid"])
            self.assertEqual(actual["message"]["content"], expected["message"]["content"])
            self.assertEqual(actual["sessionId"], new_session)
        self.assertEqual(records[-3]["parentUuid"], records[-4]["uuid"])
        chain = self.module.parent_chain(records)
        self.assertEqual(len(chain), len(records))
        self.assertEqual(chain[0], self.tail_rows[-1]["uuid"])
        self.assertIn("offline-compact:appended-tail", self.harness.obj.guard.names())
        self.assertEqual(self.harness.obj.session_id, new_session)
        self.assertEqual(self.harness.stops, 1)
        self.assertEqual(read_written(self.harness.read_fd), b"")

    def _assert_adoption_refusal_recorded(self, reason):
        """Round 21: a refusal names itself in the guard log, at its stage."""
        self.mutate_during_pass(self.append_parallel_mail)
        settings = self.warm._compaction_settings_module()
        with mock.patch.object(
            settings,
            "adopt_appended_tail",
            return_value=(False, b"0" * 32, {"reason": reason, "appended": 0}),
        ):
            self.assertFalse(self.harness.obj.attempt(command="/compact", purpose="compact"))
        events = self.harness.obj.guard.find("offline-compact:appended-tail-refused")
        self.assertTrue(events, self.harness.obj.guard.events)
        self.assertEqual(events[-1]["reason"], reason)
        self.assertIn(events[-1]["at"], {"pre-install", "post-install", "post-stop"})

    def test_refusal_gate_veto_is_recorded_at_its_stage(self):
        self._assert_adoption_refusal_recorded("gate-veto")

    def test_refusal_source_prefix_differs_is_recorded_at_its_stage(self):
        self._assert_adoption_refusal_recorded("source-prefix-differs")

    def test_refusal_tail_parent_unresolved_is_recorded_at_its_stage(self):
        self._assert_adoption_refusal_recorded("tail-parent-unresolved")

    def test_refusal_ambiguous_uuidless_tail_overlap_is_recorded_at_its_stage(self):
        self._assert_adoption_refusal_recorded("ambiguous-uuidless-tail-overlap")

    def test_refusal_digest_unchanged_is_recorded_at_its_stage(self):
        self._assert_adoption_refusal_recorded("digest-unchanged")

    def test_a_modified_prefix_abandons_as_before(self):
        def tamper(transcript):
            text = transcript.read_text(encoding="utf-8")
            transcript.write_text(
                text.replace("first line of output 0", "TAMPERED line of output 0", 1),
                encoding="utf-8",
            )

        self.mutate_during_pass(tamper)
        self.assertFalse(self.harness.obj.attempt(command="/compact", purpose="compact"))
        self.assertEqual(self.harness.installed_sessions(), [])
        failures = self.harness.obj.guard.find("offline-compact:failed")
        self.assertTrue(failures, self.harness.obj.guard.events)
        self.assertEqual(failures[-1]["reason"], "source-or-input-changed")
        self.assertNotIn("offline-compact:appended-tail", self.harness.obj.guard.names())
        self.assertEqual(self.harness.stops, 0)

    def test_parallel_tool_tail_is_adopted_during_the_real_pass(self):
        self.mutate_during_pass(self.append_parallel_mail)
        self.assertTrue(self.harness.obj.attempt(command="/compact", purpose="compact"))
        installed = self.harness.installed_sessions()
        self.assertEqual(len(installed), 1, installed)
        records = [
            json.loads(line) for line in installed[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(records), len(self.harness.rows) + len(self.tail_rows))
        prefix = records[:-len(self.tail_rows)]
        compacted_tail = next(
            row["uuid"] for row in reversed(prefix)
            if isinstance(row.get("uuid"), str) and row["uuid"]
        )
        expected = [dict(row) for row in self.tail_rows]
        for row in expected:
            if row.get("parentUuid") == self.harness.rows[-1]["uuid"]:
                row["parentUuid"] = compacted_tail
        for actual, wanted in zip(records[-len(expected):], expected):
            self.assertEqual(actual.get("uuid"), wanted.get("uuid"))
            self.assertEqual(actual.get("parentUuid"), wanted.get("parentUuid"))
            self.assertEqual(actual.get("type"), wanted.get("type"))
            self.assertEqual(actual.get("message"), wanted.get("message"))
        self.assertNotIn("uuid", records[-1])
        chain = self.module.parent_chain(records)
        prefix_chain = self.module.parent_chain(prefix)
        self.assertEqual(chain[-len(prefix_chain):], prefix_chain)
        self.assertIn(self.tail_rows[0]["uuid"], chain)
        self.assertIn(self.tail_rows[3]["uuid"], chain)
        self.assertIn("offline-compact:appended-tail", self.harness.obj.guard.names())


class _ReasonOwner:
    """The smallest owner that satisfies every source_still_current condition."""

    def __init__(self, mod, source, **overrides):
        self.session_id = "session-a"
        self.pid = 4242
        self.timer_generation = 7
        self.status = "idle"
        self.mailcortex_input_dirty = False
        self.screen_classifier = self._Classifier()
        self._pty_owned = True
        self.selector = self._Selector()
        self._mod = mod
        self._source = source
        for key, value in overrides.items():
            setattr(self, key, value)

    def _idle_anchor(self):
        return 1000.0

    def _pty_still_owned(self):
        return self._pty_owned

    class _Classifier:
        def __init__(self, state="empty"):
            self.state = state

        def prompt_input_state(self):
            return self.state

    class _Selector:
        """Pending selector events carry .data, exactly like selectors key objects."""

        def __init__(self, *kinds):
            self.events = [(types.SimpleNamespace(data=kind), 1) for kind in kinds]

        def select(self, _timeout=None):
            return self.events

        def close(self):
            pass


_UNSET = object()


class SourceStillCurrentNamesTheCondition(unittest.TestCase):
    """Bunta's seats refused with one opaque string for nine different facts.
    Every condition must name itself, every real pending event must still veto,
    and the boolean gate must keep its old answer."""

    def setUp(self):
        self.mod = load_module(
            ROOT / "all/.local/lib/dotcortex/compaction_settings.py",
            "compaction_settings_reason_probe",
        )
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        self.source = directory / "source.jsonl"
        self.source.write_bytes(b'{"uuid": "a"}\n')
        self.digest = hashlib.sha256(self.source.read_bytes()).digest()
        self.epoch = ("session-a", 4242, 7, 1000.0)

    def reason(self, owner, *, digest=_UNSET, epoch=_UNSET):
        return self.mod.source_still_current_reason(
            owner, self.source, self.digest if digest is _UNSET else digest,
            self.epoch if epoch is _UNSET else epoch,
        )

    def test_current(self):
        self.assertEqual(self.reason(_ReasonOwner(self.mod, self.source)), "current")

    def test_session(self):
        owner = _ReasonOwner(self.mod, self.source, session_id="session-b")
        self.assertEqual(self.reason(owner), "session-changed")

    def test_pid(self):
        owner = _ReasonOwner(self.mod, self.source, pid=4343)
        self.assertEqual(self.reason(owner), "pid-changed")

    def test_timer_generation(self):
        owner = _ReasonOwner(self.mod, self.source, timer_generation=8)
        self.assertEqual(self.reason(owner), "timer-generation-changed")

    def test_idle_anchor(self):
        owner = _ReasonOwner(self.mod, self.source)
        owner._idle_anchor = lambda: 2000.0
        self.assertEqual(self.reason(owner), "idle-anchor-changed")

    def test_status_not_idle(self):
        owner = _ReasonOwner(self.mod, self.source, status="active", turn_open=True)
        self.assertEqual(self.reason(owner), "status-not-idle")

    def test_queued_input(self):
        owner = _ReasonOwner(self.mod, self.source, mailcortex_input_dirty=True)
        self.assertEqual(self.reason(owner), "queued-input")

    def test_source_changed(self):
        owner = _ReasonOwner(self.mod, self.source)
        self.assertEqual(self.reason(owner, digest=b"0" * 32), "source-changed")

    def test_no_classifier(self):
        owner = _ReasonOwner(self.mod, self.source, screen_classifier=None)
        self.assertEqual(self.reason(owner), "no-classifier")

    def test_draft(self):
        # idle-is-idle (2026-12-11): a draft never vetoes adoption -- the
        # screen classification is not a condition any more.
        owner = _ReasonOwner(self.mod, self.source)
        owner.screen_classifier = owner._Classifier("draft text")
        self.assertEqual(self.reason(owner), "current")

    def test_pty_not_owned(self):
        owner = _ReasonOwner(self.mod, self.source, _pty_owned=False)
        self.assertEqual(self.reason(owner), "pty-not-owned")

    def test_inotify_watcher_is_not_a_pending_input(self):
        owner = _ReasonOwner(self.mod, self.source)
        owner.selector = owner._Selector("inotify")
        self.assertEqual(self.reason(owner), "current")

    def test_stdin_master_and_server_still_veto(self):
        for kind in ("stdin", "master", "server"):
            owner = _ReasonOwner(self.mod, self.source)
            owner.selector = owner._Selector(kind)
            self.assertEqual(self.reason(owner), "pty-readable", kind)
            mixed = _ReasonOwner(self.mod, self.source)
            mixed.selector = mixed._Selector("inotify", kind)
            self.assertEqual(self.reason(mixed), "pty-readable", kind)

    def test_epoch_unavailable(self):
        owner = _ReasonOwner(self.mod, self.source)
        self.assertEqual(self.reason(owner, epoch=None), "epoch-unavailable")
        self.assertEqual(self.reason(owner, epoch=("session-a", 4242)), "epoch-unavailable")

    def test_boolean_gate_unchanged(self):
        self.assertTrue(self.mod.source_still_current(
            _ReasonOwner(self.mod, self.source), self.source, self.digest, self.epoch))
        owner = _ReasonOwner(self.mod, self.source, mailcortex_input_dirty=True)
        self.assertFalse(self.mod.source_still_current(
            owner, self.source, self.digest, self.epoch))


class RealInotifyWatcherDoesNotVetoAdoption(AlarmLeakGuard):
    """Bunta 2026-12-04, item 2: with the REAL Inotify class, saving the copy
    into the watched folder must leave the gate answering "current"."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_real_inotify")

    def test_installing_the_copy_into_the_watched_folder_keeps_the_gate_current(self):
        import selectors
        settings = self.warm._compaction_settings_module()
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        transcript = directory / "session.jsonl"
        transcript.write_text('{"uuid": "a"}\n', encoding="utf-8")
        watcher = self.warm.Inotify(directory)
        self.addCleanup(watcher.close)
        selector = selectors.DefaultSelector()
        selector.register(watcher.fd, selectors.EVENT_READ, "inotify")
        self.addCleanup(selector.close)
        owner = _ReasonOwner(settings, transcript)
        owner.selector = selector
        epoch = ("session-a", 4242, 7, 1000.0)
        digest = hashlib.sha256(transcript.read_bytes()).digest()
        # The compactor's own copy lands inside the watched folder.
        installed = directory / "compacted.jsonl"
        installed.write_text('{"uuid": "b"}\n', encoding="utf-8")
        deadline = time.time() + 5
        while time.time() < deadline and not selector.select(0):
            time.sleep(0.02)
        self.assertTrue(selector.select(0), "the inotify event never arrived")
        self.assertEqual(
            settings.source_still_current_reason(owner, transcript, digest, epoch),
            "current",
        )
        self.assertTrue(settings.source_still_current(owner, transcript, digest, epoch))


class BeforeStopFailureRemovesInstalledCopy(AlarmLeakGuard):
    """Bunta 2026-12-04, item 5: behaviour, not source text -- after a
    before-stop failure the installed copy is gone and the transcript is intact."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_before_stop_cleanup")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.tmp = Path(self.directory.name)
        self.before = self.harness_transcript = None
        self.harness = Harness(
            self.warm, self.tmp, mode="deterministic", usage_limit_until=time.time() + 600
        )
        self.addCleanup(self.harness.close)

    def mutate_during_pass(self, mutate):
        real_compact = self.module.compact

        def compact_with_new_mail(source, out, archive, **kwargs):
            result = real_compact(source, out, archive, **kwargs)
            mutate(self.harness.transcript)
            return result

        self.module.compact = compact_with_new_mail
        self.addCleanup(lambda: setattr(self.module, "compact", real_compact))

    def append_parallel_mail(self, transcript):
        parent = self.harness.rows[-1]["uuid"]
        assistant = {
            "type": "assistant",
            "uuid": str(uuid.uuid4()),
            "parentUuid": parent,
            "sessionId": SESSION,
            "message": {
                "role": "assistant",
                "id": "msg-before-stop",
                "content": [{"type": "tool_use", "id": "toolu_bs_%d" % index,
                             "name": "Bash", "input": {"command": "bs-%d" % index}}
                            for index in range(3)],
            },
        }
        with transcript.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(assistant) + "\n")
        self.after_mutation = transcript.read_bytes()

    def test_installed_copy_is_gone_and_transcript_untouched(self):
        settings = self.warm._compaction_settings_module()
        calls = {"count": 0}

        def veto_after_install(owner, source, digest, epoch):
            calls["count"] += 1
            # Every pre-install gate passes; the post-install before-stop check
            # is the one that refuses, exactly as mail arriving mid-pass does.
            return "current" if calls["count"] < 2 else "queued-input"

        with mock.patch.object(settings, "source_still_current_reason", veto_after_install), \
                mock.patch.object(
                    settings,
                    "adopt_appended_tail",
                    return_value=(False, b"0" * 32, {"reason": "gate-veto", "appended": 0}),
                ):
            self.assertFalse(self.harness.obj.attempt(command="/compact", purpose="compact"))
        self.assertGreaterEqual(calls["count"], 2)
        self.assertEqual(self.harness.installed_sessions(), [],
                         "a refused pass must not leave its installed copy behind")
        events = self.harness.obj.guard.find("offline-compact:failed")
        self.assertTrue(events)
        self.assertIn("veto", events[-1])
        self.assertEqual(events[-1]["veto"], "queued-input")


class CompactionBusyTests(unittest.TestCase):
    """What holds a requested pass: genuine work, never a background shell."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_busy_tests")

    def owner(self, **overrides):
        base = dict(compacting=False, turn_open=False, status="idle",
                    activity_only_active=False, transcript_path=None)
        base.update(overrides)
        return types.SimpleNamespace(**base)

    def test_busy_waits_background_does_not(self):
        warm = self.warm
        self.assertEqual(warm.compaction_busy(self.owner(turn_open=True)), "turn-open")
        self.assertEqual(warm.compaction_busy(self.owner(status="active")), "session-active")
        self.assertIsNone(warm.compaction_busy(self.owner(status="active", activity_only_active=True)))
        self.assertEqual(warm.compaction_busy(self.owner(compacting=True)), "already-compacting")

    def test_an_open_tool_use_holds_a_requested_pass(self):
        warm = self.warm
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "session.jsonl"
            record = {"type": "assistant", "sessionId": SESSION, "message": {"content": [
                {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}]}}
            path.write_text(json.dumps(record) + "\n", encoding="utf-8")
            owner = self.owner(transcript_path=str(path))
            self.assertEqual(warm.compaction_busy(owner, time.time()), "tool-use-open")

    def test_detached_sidechain_does_not_make_a_completed_main_turn_busy(self):
        warm = self.warm
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "session.jsonl"
            path.write_text(json.dumps({"type": "assistant", "message": {"content": []}}) + "\n")
            with mock.patch.object(warm, "newest_sidechain_write", return_value=time.time()):
                self.assertIsNone(warm.compaction_busy(self.owner(transcript_path=str(path))))
                self.assertEqual(warm.compaction_busy(self.owner(transcript_path=str(path), turn_open=True)),
                                 "turn-open")

class SubagentAndLastMomentPassGateTests(AlarmLeakGuard):
    """R-0070 busy proof and the last-moment pass gate.

    A foreground subagent is still writing only while its main-transcript
    tool call has no result: that open call blocks arming and the pass (also
    when several parallel calls share a message and one remains open).  A
    background agent's recent sidechain write blocks neither.  A prompt or a
    tool call beginning at the last moment before the armed pass fires still
    makes the pass give way through the existing gates.
    """

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_subagent_busy")
        cls.module = cls.warm._offline_compact_module()
        assert cls.module is not None and cls.module.__file__ == str(MODULE)

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def seat(self, name):
        harness = Harness(self.warm, self.tmp / name, mode="deterministic", tokens=850_000)
        self.harnesses.append(harness)
        obj = harness.obj
        obj.current_context_window_tokens = 1_000_000
        obj.current_tokens = 850_000
        obj.completed_turn_epoch = 3
        obj.last_normal_stop = time.time() - 10.0
        obj.last_local_input = None
        obj.last_lifecycle_activity = None
        obj.transcript_activity_at = None
        obj.status = "idle"
        obj.turn_open = False
        obj.activity_only_active = False
        obj.dirty = True
        obj.cache_idle_seconds = 3300
        obj.cache_ttl_seconds = 3600
        obj.cache_policy = {"mode": "test"}
        obj.current_model = "claude-test"
        obj.timer_deadline = None
        obj.timer_kind = None
        obj.hold_timer = None
        obj.dialog_timer = None
        obj.offline_size_attempt_epoch = None
        obj.offline_compact_stage = None
        obj.status_snapshot_epoch = None
        obj.status_snapshot_error_epoch = None
        obj.transcript_inode = harness.transcript.stat().st_ino
        obj.transcript_offset = harness.transcript.stat().st_size
        obj.transcript_partial = b""
        return harness

    def append_main_record(self, harness, record):
        with harness.transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
        harness.obj.transcript_offset = harness.transcript.stat().st_size

    def append_open_tool(self, harness, *, parallel=False):
        if parallel:
            blocks = [
                {"type": "tool_use", "id": "toolu_closed_%d" % index,
                 "name": "Task", "input": {"prompt": "parallel work"}}
                for index in range(2)
            ] + [{"type": "tool_use", "id": "toolu_open",
                  "name": "Task", "input": {"prompt": "still running"}}]
        else:
            blocks = [{"type": "tool_use", "id": "toolu_open",
                       "name": "Task", "input": {"prompt": "foreground work"}}]
        self.append_main_record(harness, {
            "type": "assistant",
            "uuid": "assistant-open-%s" % ("parallel" if parallel else "single"),
            "parentUuid": harness.rows[-1]["uuid"],
            "sessionId": SESSION,
            "message": {"role": "assistant", "id": "msg-open", "content": blocks},
        })
        if parallel:
            self.append_main_record(harness, {
                "type": "user",
                "uuid": "user-results-two",
                "parentUuid": "assistant-open-parallel",
                "sessionId": SESSION,
                "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_closed_%d" % index,
                     "content": "done"}
                    for index in range(2)
                ]},
            })

    def append_background_agent(self, harness):
        self.append_main_record(harness, {
            "type": "assistant",
            "uuid": "assistant-background",
            "parentUuid": harness.rows[-1]["uuid"],
            "sessionId": SESSION,
            "message": {"role": "assistant", "id": "msg-background", "content": [
                {"type": "tool_use", "id": "toolu_background", "name": "Task",
                 "input": {"prompt": "background work", "run_in_background": True}},
            ]},
        })
        self.append_main_record(harness, {
            "type": "user",
            "uuid": "user-background-result",
            "parentUuid": "assistant-background",
            "sessionId": SESSION,
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_background",
                 "content": "started in background"},
            ]},
        })

    def write_sidechain(self, harness):
        folder = harness.transcript.with_suffix("") / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "agent-writing.jsonl"
        path.write_text(json.dumps({
            "type": "assistant", "isSidechain": True,
            "message": {"content": [{"type": "text", "text": "still writing"}]},
        }) + "\n", encoding="utf-8")
        stamp = time.time()
        os.utime(path, (stamp, stamp))

    def test_foreground_writing_subagent_blocks_arming_and_pass(self):
        settings = self.warm._compaction_settings_module()
        for parallel in (False, True):
            with self.subTest(parallel=parallel):
                arm = self.seat("foreground-arm-%s" % parallel)
                self.append_open_tool(arm, parallel=parallel)
                self.write_sidechain(arm)
                self.assertFalse(settings.schedule_size_compaction(arm.obj))
                self.assertIsNone(arm.obj.timer_deadline)
                self.assertEqual(
                    self.warm.compaction_busy(arm.obj, time.time()), "tool-use-open")

                pas = self.seat("foreground-pass-%s" % parallel)
                self.append_open_tool(pas, parallel=parallel)
                self.write_sidechain(pas)
                self.assertEqual(
                    self.warm.Supervisor._offline_compact_pass(pas.obj),
                    ("refused", "tool-use-open"))
                self.assertEqual(pas.stops, 0)
                self.assertEqual(pas.installed_sessions(), [])

    def test_background_writing_agent_blocks_neither_arming_nor_pass(self):
        settings = self.warm._compaction_settings_module()
        arm = self.seat("background-arm")
        self.append_background_agent(arm)
        self.write_sidechain(arm)
        self.assertIsNone(self.warm.compaction_busy(arm.obj, time.time()))
        self.assertTrue(settings.schedule_size_compaction(arm.obj))
        self.assertIsNotNone(arm.obj.timer_deadline)

        pas = self.seat("background-pass")
        self.append_background_agent(pas)
        self.write_sidechain(pas)
        self.assertIsNone(self.warm.compaction_busy(pas.obj, time.time()))
        outcome, reason = self.warm.Supervisor._offline_compact_pass(pas.obj)
        self.assertEqual(outcome, "landed", reason)
        self.assertEqual(pas.stops, 1)
        self.assertEqual(len(pas.installed_sessions()), 1)

    def test_prompt_just_before_the_armed_pass_fires_refuses_it(self):
        harness = self.seat("last-moment-prompt")
        obj = harness.obj
        self.assertTrue(
            self.warm._compaction_settings_module().schedule_size_compaction(obj))
        generation = obj.timer_generation
        reply = obj._handle_event({
            "kind": "event", "channel": obj.channel,
            "event": "user-prompt-submit", "session_id": SESSION,
        })
        self.assertTrue(reply.get("ok"), reply)
        self.assertTrue(obj.turn_open)
        self.assertEqual(obj.status, "active")
        self.assertEqual(obj.timer_generation, generation + 1)
        self.assertEqual(self.warm.compaction_busy(obj), "turn-open")
        self.assertFalse(obj.attempt(generation, command="/compact", purpose="compact"))
        self.assertEqual(obj.last_gate_rejection_reason, "stale-timer")
        self.assertEqual(harness.stops, 0)
        self.assertEqual(harness.installed_sessions(), [])

    def test_tool_call_just_before_the_armed_pass_fires_refuses_it(self):
        harness = self.seat("last-moment-tool")
        obj = harness.obj
        self.assertTrue(
            self.warm._compaction_settings_module().schedule_size_compaction(obj))
        generation = obj.timer_generation
        self.append_open_tool(harness)
        self.write_sidechain(harness)
        self.assertEqual(self.warm.compaction_busy(obj), "tool-use-open")
        self.assertFalse(obj.attempt(generation, command="/compact", purpose="compact"))
        self.assertEqual(obj.last_gate_rejection_reason, "tool-use-open")
        self.assertEqual(harness.stops, 0)
        self.assertEqual(harness.installed_sessions(), [])

    def test_prompt_submit_after_install_still_aborts_before_child_stop(self):
        harness = self.seat("last-moment-post-install")
        obj = harness.obj
        original_install = self.module.install_as_session

        def install_while_prompt_arrives(*args, **kwargs):
            installed = original_install(*args, **kwargs)
            obj._handle_event({
                "kind": "event", "channel": obj.channel,
                "event": "user-prompt-submit", "session_id": SESSION,
            })
            return installed

        with mock.patch.object(self.module, "install_as_session",
                               install_while_prompt_arrives):
            outcome, reason = self.warm.Supervisor._offline_compact_pass(obj)
        self.assertEqual(
            (outcome, reason), ("failed", "source-or-input-changed-before-stop"))
        self.assertEqual(harness.stops, 0)
        self.assertEqual(harness.installed_sessions(), [])


class NoCountdownTests(AlarmLeakGuard):
    """R-0093: compaction follows real idle; nothing counts down while in use."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_no_countdown")

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def seat(self, *, outcome="landed"):
        warm = self.warm
        harness = Harness(
            warm, self.tmp / ("h%d" % len(self.harnesses)), mode="deterministic"
        )
        self.harnesses.append(harness)
        obj = harness.obj
        warm.CACHE_WINDOW_COMPACT_SECONDS = 3300  # actual continuous-main-idle rule
        # real implementations the fixture fakes; only the run dir and state
        # writes stay local to the test
        obj._refresh_cache_policy_for_action = (
            lambda: warm.Supervisor._refresh_cache_policy_for_action(obj)
        )
        obj._idle_window_open = lambda: warm.Supervisor._idle_window_open(obj)
        obj._injection_idle_boundary = lambda purpose: obj.last_normal_stop or 1.0
        obj.cache_policy = {"mode": "fallback"}
        obj.calls = []
        obj.manual_flags = []
        obj.socket_path = str(self.tmp / "ctl.sock")
        obj.channel_specs = ()
        obj.state = lambda: {}  # the control reply's state block is not under test

        def attempt_pass(manual=False):
            # the trigger is real; the pass itself is replaced by its verdict
            obj.manual_flags.append(manual)
            due, reason = obj._offline_compact_trigger(manual=manual)
            obj.calls.append((due, reason))
            return (outcome, "test") if due else ("not-due", reason)

        obj._offline_compact_attempt = attempt_pass
        return harness

    def used_seat(self, *, idle_age):
        """A seat launched long ago, many turns since, last turn idle_age ago."""
        harness = self.seat()
        obj = harness.obj
        obj.cache_idle_seconds = 3300
        obj.last_normal_stop = time.time() - idle_age
        obj.timer_deadline = None
        obj.timer_kind = "compact"
        return harness

    def test_a_seat_in_use_is_never_compacted_however_long_it_has_run(self):
        obj = self.used_seat(idle_age=61.0).obj
        due, reason = obj._offline_compact_trigger()
        self.assertEqual((due, reason), (False, "cache-warm"))

    def test_every_new_turn_restarts_the_whole_wait(self):
        warm = self.warm
        fake = types.SimpleNamespace(
            enabled=True, dirty=True, status="idle", compacting=False,
            pid=os.getpid(), transcript_quiescence_deadline=None,
            recovery_pending=False, cache_profile="long", cache_idle_seconds=3300,
            cache_ttl_seconds=3600, cache_policy={"mode": "fallback"},
            current_model=None, channel="claude-fake", timer_generation=0,
            _read_snapshot=lambda: ({}, None),
            _guard_log=lambda event, **fields: None,
            _debug=lambda message: None, _write_state=lambda: None,
        )
        real_now, clock = warm.now, [1_000_000.0]
        warm.now = lambda: clock[0]
        try:
            for turn in range(20):            # ten hours of steady work
                clock[0] += 1800.0
                fake.last_normal_stop, fake.timer_deadline = clock[0], None
                warm.Supervisor.arm(fake)
                self.assertGreater(fake.timer_deadline, clock[0] + 3000, turn)
        finally:
            warm.now = real_now

    def test_a_countdown_left_on_disk_by_the_old_code_is_never_read(self):
        for name in ("compact_latch_arm", "compact_latch_note_failure"):
            self.assertFalse(hasattr(self.warm, name), name)
        for name in ("_load_compact_latch", "_save_compact_latch"):
            self.assertFalse(hasattr(self.warm.Supervisor, name), name)

    def test_a_seat_idle_past_the_window_is_due(self):
        obj = self.used_seat(idle_age=3400.0).obj
        due, reason = obj._offline_compact_trigger()
        self.assertEqual((due, reason), (True, "cache-cold"))

    def test_background_notifications_preserve_the_main_stop_deadline(self):
        warm = self.warm
        obj = self.used_seat(idle_age=0).obj
        obj.last_normal_stop = obj.last_lifecycle_activity = 1000.0
        obj.last_rearm_reason = None
        obj.decider_compact_hold_until = None
        obj._note_lifecycle_event = lambda: None
        obj._close_development_channel_acceptance = lambda reason: None
        obj.rearm = lambda reason: warm.Supervisor.rearm(obj, reason)
        clock = [1000.0]
        with mock.patch.object(warm, "now", side_effect=lambda: clock[0]), \
                mock.patch.object(warm, "measured_cache_window",
                                  return_value=(3300, 3600, {"mode": "test"})):
            warm.Supervisor.arm(obj)
            for moment in (4000.0, 4200.0, 4299.0):
                clock[0] = moment
                result = obj._handle_event({"kind": "event", "channel": obj.channel,
                                           "event": "session-activity", "session_id": SESSION})
                self.assertTrue(result["ok"])
                self.assertEqual(obj.timer_deadline, 4300.0)
                self.assertEqual(obj._idle_anchor(), 1000.0)
                self.assertFalse(obj.turn_open)
            clock[0] = 4300.0
            generation = obj.timer_generation
            obj.timer_deadline = obj.timer_kind = None
            self.assertTrue(obj.attempt(generation))
            self.assertEqual(obj.calls, [(True, "cache-cold")])

    def test_new_transcript_uncertainty_after_drain_vetoes_every_adoption_gate(self):
        obj = self.seat().obj
        settings = self.warm._compaction_settings_module()
        epoch = (obj.session_id, obj.pid, obj.timer_generation, obj._idle_anchor())
        digest = hashlib.sha256(obj.transcript_path.read_bytes()).digest()
        obj.transcript_gate_active = lambda: obj.transcript_gate_blocked
        for blocked, partial in ((True, b""), (False, b"{")):
            with self.subTest(blocked=blocked, partial=partial):
                def drain():
                    obj.transcript_gate_blocked = blocked
                    obj.transcript_partial = partial
                obj._drain_compaction_events = drain
                self.assertFalse(settings.owner_input_quiet(obj))
                self.assertNotEqual(settings.source_still_current_reason(
                    obj, obj.transcript_path, digest, epoch), "current")
                self.assertFalse(settings.source_adoption_permitted(obj, epoch))
        obj._drain_compaction_events = lambda: None
        obj.transcript_gate_blocked = False
        obj.transcript_partial = b""
        self.assertTrue(settings.owner_input_quiet(obj))
        self.assertEqual(settings.source_still_current_reason(
            obj, obj.transcript_path, digest, epoch), "current")
        self.assertTrue(settings.source_adoption_permitted(obj, epoch))

    def test_verified_small_epoch_does_not_create_a_periodic_compaction(self):
        warm = self.warm
        obj = self.seat(outcome="not-needed").obj
        obj.last_normal_stop = obj.last_lifecycle_activity = 1000.0
        with mock.patch.object(warm, "now", return_value=4300.0):
            obj.timer_deadline = obj.timer_kind = None
            self.assertFalse(obj.attempt(obj.timer_generation))
            self.assertFalse(obj._idle_compaction_pending())
            obj._rearm_main_idle_wait()
            self.assertIsNone(obj.timer_deadline)
        with mock.patch.object(warm, "now", return_value=7600.0):
            obj._rearm_main_idle_wait()
            self.assertIsNone(obj.timer_deadline)
            self.assertEqual(len(obj.calls), 1)

    def test_uncertain_wake_latch_reconciles_only_after_a_later_empty_completed_turn(self):
        obj = self.seat().obj
        settings = self.warm._compaction_settings_module()
        obj.mailcortex_input_dirty = True
        obj.mailcortex_delivery = {"status": "unknown", "epoch": 1}
        obj.completed_turn_epoch = 2
        self.assertTrue(settings.owner_input_quiet(obj))
        self.assertFalse(obj.mailcortex_input_dirty)
        self.assertEqual(obj.mailcortex_delivery["status"], "unknown")
        # idle-is-idle (2026-12-11): the prompt-box read no longer gates this
        # reconciliation -- a draft does not keep the latch closed.  The latch
        # settles on a later completed main turn with an owned prompt and no
        # local input after the Stop; otherwise queued input still vetoes.
        for draft, input_at, epoch, quiet in (("nonempty", None, 2, True),
                                             ("empty", obj.last_normal_stop + 1, 2, False),
                                             ("empty", None, 1, False)):
            with self.subTest(draft=draft, input_at=input_at, epoch=epoch):
                obj.mailcortex_input_dirty = True
                obj.screen_classifier = types.SimpleNamespace(prompt_input_state=lambda: draft)
                obj.last_local_input, obj.completed_turn_epoch = input_at, epoch
                self.assertEqual(settings.owner_input_quiet(obj), quiet, draft)
                self.assertEqual(obj.mailcortex_input_dirty, not quiet, draft)

    def test_cache_policy_cannot_postpone_the_fifty_five_minute_due_rule(self):
        warm = self.warm
        obj = self.used_seat(idle_age=0).obj
        obj.last_normal_stop = obj.last_lifecycle_activity = 1000.0
        with mock.patch.object(warm, "now", return_value=4300.0), \
                mock.patch.object(warm, "measured_cache_window",
                                  return_value=(10000, 11000, {"mode": "test"})):
            obj.cache_idle_seconds = 10000
            self.assertTrue(obj.attempt(obj.timer_generation))
            self.assertEqual(obj.calls, [(True, "cache-cold")])

    def warm_seat(self):
        """A seat whose cache window has NOT elapsed."""
        harness = self.seat()
        obj = harness.obj
        obj.cache_idle_seconds = 3600  # warm: the idle wait is still ahead
        obj.last_normal_stop = time.time() - 5.0
        obj.timer_deadline = None
        return harness

    def test_manual_runs_on_a_warm_cache_and_the_timer_still_waits(self):
        harness = self.warm_seat()
        obj = harness.obj
        # the timer-driven pass is not due yet: the policy refresh re-arms the
        # timer and returns before the pass, which is the 10/55 wait itself
        self.assertFalse(
            obj.attempt(expected_generation=obj.timer_generation,
                        command="/compact", purpose="compact")
        )
        self.assertEqual(obj.calls, [])
        self.assertIsNotNone(obj.timer_deadline)
        # a person asking for it now skips the wait, not the pass
        self.assertTrue(
            obj.attempt(expected_generation=obj.timer_generation,
                        command="/compact", purpose="compact", manual=True)
        )
        self.assertEqual(obj.calls[-1], (True, "manual"))
        self.assertTrue(obj.manual_flags[-1])

    def test_the_control_trigger_is_manual_and_the_reason_says_so(self):
        harness = self.warm_seat()
        obj = harness.obj
        reply = obj._handle_control(
            {"kind": "control", "channel": obj.channel, "command": "trigger"}
        )
        self.assertTrue(reply.get("ok"), reply)
        self.assertEqual(obj.calls[-1], (True, "manual"))
        self.assertTrue(obj.manual_flags[-1])

    def test_manual_still_refuses_a_genuinely_busy_seat(self):
        """The busy read is real here, not the stubbed pass verdict."""
        with self.subTest(busy="open turn"):
            harness = self.warm_seat()
            obj = harness.obj
            obj.turn_open = True
            outcome, reason = self.warm.Supervisor._offline_compact_pass(obj, manual=True)
            self.assertEqual((outcome, reason), ("refused", "turn-open"))
        with self.subTest(busy="unanswered tool"):
            harness = self.warm_seat()
            obj = harness.obj
            record = {"type": "assistant", "sessionId": SESSION,
                      "message": {"content": [
                          {"type": "tool_use", "id": "toolu_manual",
                           "name": "Bash", "input": {}}]}}
            obj.transcript_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
            outcome, reason = self.warm.Supervisor._offline_compact_pass(obj, manual=True)
            self.assertEqual((outcome, reason), ("refused", "tool-use-open"))

    def test_the_due_rule_takes_manual_but_never_over_a_live_turn(self):
        due = self.warm.offline_compact_due
        self.assertEqual(
            due(status="idle", idle_age=10, cache_idle_seconds=3300,
                usage_limited=False, manual=True),
            (True, "manual"),
        )
        self.assertEqual(
            due(status="active", idle_age=10, cache_idle_seconds=3300,
                usage_limited=False, manual=True),
            (False, "seat-active"),
        )
        # without the flag the same inputs still wait for the window
        self.assertEqual(
            due(status="idle", idle_age=10, cache_idle_seconds=3300,
                usage_limited=False),
            (False, "cache-warm"),
        )


class _ReplayStop(Exception):
    pass


class _ReplaySelector:
    def __init__(self, advance):
        self.advance = advance

    def register(self, fileobj, events, data=None):
        return types.SimpleNamespace(data=data)

    def unregister(self, fileobj):
        return None

    def close(self):
        return None

    def select(self, timeout=None):
        self.advance(timeout)
        return []


class SizeRuleReplayTests(AlarmLeakGuard):
    """The 26 December night generalized to R-0449: 85% seat, failed unsubmitted
    wake, turns ending with pauses of 120, 180, 360 and 570 seconds -- never 55
    quiet minutes."""

    @classmethod
    def setUpClass(cls):
        cls.warm = load_module(WARM, "claude_warm_size_replay")

    def setUp(self):
        super().setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.tmp = Path(self.directory.name)
        self.harnesses = []

    def tearDown(self):
        for harness in self.harnesses:
            harness.close()
        self.directory.cleanup()

    def test_a_seat_at_85_percent_compacts_in_the_first_pause_after_a_failed_wake(self):
        warm = self.warm
        clock = [1_700_000_000.0]

        def now():
            return clock[0]

        harness = Harness(warm, self.tmp, mode="deterministic", tokens=850_000)
        self.harnesses.append(harness)
        obj = harness.obj
        obj.snapshot_path = self.tmp / "status.json"
        obj.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        obj.status = "idle"
        obj.turn_open = False
        obj.activity_only_active = False
        obj.dirty = True
        obj.completed_turn_epoch = 0
        obj.last_normal_stop = None
        obj.last_local_input = None
        obj.last_lifecycle_activity = None
        obj.transcript_quiescence_deadline = None
        obj.timer_deadline = None
        obj.timer_kind = None
        obj.timer_generation = 0
        obj.offline_compact_stage = None
        obj.offline_refusal_recheck_count = 0
        obj.offline_refusal_reasons = []
        obj.offline_stall_due_at = None
        obj.offline_retry_timer = False
        obj.offline_retry_armed_at = None
        obj.offline_retry_armed_epoch = None
        obj.offline_compact_retry_count = 0
        obj.lifecycle_health = "wired"
        obj.lifecycle_deadline = 0.0
        obj.pid = os.getpid()
        obj.hold_timer = None
        obj.dialog_timer = None
        obj.status_snapshot_epoch = None
        obj.status_snapshot_error_epoch = None
        obj.cache_profile = "long"
        obj.cache_profile_requested = "long"
        obj.cache_idle_seconds = 3300
        obj.cache_ttl_seconds = 3600
        obj.cache_policy = {"mode": "test"}
        obj.current_model = "claude-test"
        obj.current_context_window_tokens = None
        obj.screen_state = "idle"
        obj.watched_servers = ()
        obj.channel_specs = ()
        obj.recovery_pending = False
        obj.recovery_awaiting = False
        obj.recovery_command_inflight = False
        obj.recovery_expected_stop = False
        obj.recovery_ignore_next_stop = False
        obj.development_channel_accept_deadline = None
        obj.shutdown_requested = False
        obj.preservation_state = None
        obj.main_idle_checkpoint = None
        obj.decider_compact_hold_until = None
        # a wake that failed before anything was sent, before the first pause
        obj.mailcortex_input_dirty = True
        obj.mailcortex_delivery = {
            "request_id": "req-failed", "status": "unknown", "epoch": 0,
            "stage": "render", "reason": "draft-not-observed",
            "submit_attempted": False, "text": "mail wake that never submitted",
        }
        obj._read_snapshot = warm.Supervisor._read_snapshot.__get__(obj)
        obj._refresh_cache_policy_for_action = (
            warm.Supervisor._refresh_cache_policy_for_action.__get__(obj))
        obj._idle_window_open = warm.Supervisor._idle_window_open.__get__(obj)
        attempts = []

        def offline_attempt(manual=False):
            attempts.append(clock[0])
            return ("landed", None)

        obj._offline_compact_attempt = offline_attempt
        obj._check_channel_attach = lambda: None
        obj._expire_development_channel_acceptance = lambda: None
        obj._check_lifecycle_hooks = lambda: None
        obj._check_starting_stall = lambda: None
        obj._flush_input_classifier = lambda: None
        obj._record_transcript_activity = lambda: None
        obj._ensure_control_socket = lambda: None
        obj._cleanup_terminal_modes = lambda: None
        obj._restore_terminal = lambda: None
        obj.cleanup = lambda: None
        obj.launch = lambda: None
        obj._child_has_exited = lambda: False
        obj.herdr = types.SimpleNamespace(
            heartbeat=lambda *a, **k: None, release=lambda *a, **k: None)
        obj.preservation_federation = types.SimpleNamespace(
            poll=lambda: None, next_poll=None, bridge_thread=None)
        obj.next_hold_gate_poll = float("inf")
        obj.next_busy_backstop_check = float("inf")
        obj.next_debug_bound = float("inf")
        obj.next_transcript_poll = float("inf")

        def write_status():
            path = obj.snapshot_path
            temporary = path.with_name(".status-replay.tmp")
            temporary.write_text(json.dumps({
                "channel": obj.channel, "session_id": obj.session_id,
                "model": "claude-test",
                "current_input_context_tokens": 850_000,
                "context_window_tokens": 1_000_000,
                "update_timestamp": clock[0],
            }), encoding="utf-8")
            temporary.replace(path)

        events = []
        starts = [clock[0]]
        for duration in (120, 180, 360, 570):
            starts.append(starts[-1] + duration)
        for when in starts:
            def stop_at(_when=when):
                obj.status = "active"
                obj.turn_open = True
                obj.activity_only_active = False
                write_status()
                reply = obj._handle_event({
                    "kind": "event", "channel": obj.channel, "event": "stop",
                    "session_id": SESSION, "stop_hook_active": False,
                })
                obj.turn_open = False
            events.append((when, stop_at))
        events.sort(key=lambda item: item[0])
        end = starts[-1] + 60.0

        def advance(timeout):
            if clock[0] >= end:
                raise _ReplayStop()
            step = 0.05
            if timeout is not None and timeout > 0:
                step = min(1.0, max(0.05, timeout))
            target = clock[0] + step
            if events:
                target = min(target, events[0][0])
            clock[0] = max(clock[0] + 0.0001, target)
            while events and events[0][0] <= clock[0]:
                _when, fire = events.pop(0)
                fire()

        obj.selector = _ReplaySelector(advance)
        with mock.patch.object(warm, "now", now), \
                mock.patch.object(warm, "monotonic", now), \
                mock.patch.object(time, "time", now), \
                mock.patch.object(warm, "CACHE_WINDOW_COMPACT_SECONDS", 3300), \
                mock.patch.object(warm, "measured_cache_window",
                                  return_value=(3300, 3600, {"mode": "test"})), \
                mock.patch.object(warm, "TRANSCRIPT_QUIESCENCE_SECONDS", 0.1), \
                mock.patch.object(warm, "NATIVE_COMPACTION_FALLBACK", True):
            try:
                obj.run()
            except _ReplayStop:
                pass
        self.assertTrue(
            attempts,
            "no offline pass started during the four pauses: %r" % (obj.guard.events,))
        self.assertGreaterEqual(attempts[0], starts[0])
        self.assertLess(attempts[0], starts[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
