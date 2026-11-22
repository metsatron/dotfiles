#!/usr/bin/env python3
"""TDD suite for the portable Hermes pVox reply adapter and mute guard.

No real pvox, SSH, network or audible playback: every routing assertion uses a
stub relay in a temporary HERMES_HOME.  Run with either CPython 3.13 or 3.14:

    python3 all/.local/share/dotcortex/tests/test-hermes-voice-adapter.py -v
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]
ADAPTER = REPO / "all" / ".hermes" / "agent-hooks" / "hermes_voice.py"
GUARD = REPO / "all" / ".local" / "bin" / "hermes-voice-guard"
TEXT = "Hermes here. The voice lane is portable now and this reply should be spoken exactly once."

LEGACY_SHIM = '''#!/usr/bin/env python3
"""Legacy 2026-11-01 shim: runs the surviving cpython-313 bytecode."""
import runpy
import sys
from pathlib import Path

PYC = Path(__file__).resolve().parent / "__pycache__" / "hermes_voice.cpython-313.pyc"

def main() -> int:
    if sys.version_info[:2] != (3, 13):
        print(
            f"hermes_voice: compiled module is cpython-313 but this is "
            f"{sys.version_info.major}.{sys.version_info.minor}",
            file=sys.stderr,
        )
        return 1
    if not PYC.is_file():
        print(f"hermes_voice: compiled module missing at {PYC}", file=sys.stderr)
        return 1
    runpy.run_path(str(PYC), run_name="__main__")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''

STUB = '''#!/usr/bin/env python3
import json, os, sys, time
data = sys.stdin.read()
time.sleep(float(os.environ.get("STUB_DELAY", "0.05")))
record = {
    "argv": sys.argv,
    "env_agent": os.environ.get("CLAUDE_WARM_HERDR_AGENT"),
    "stdin": data,
    "pid": os.getpid(),
}
with open(os.environ["STUB_RECEIPT"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(record) + "\\n")
'''


def python314() -> str | None:
    candidates = [
        os.environ.get("PYTHON314"),
        shutil.which("python3.14"),
        str(Path.home() / ".local" / "bin" / "python3.14"),
        "/usr/local/bin/python3.14",
        "/usr/bin/python3.14",
    ]
    candidates += sorted(glob.glob(str(Path.home() / ".local/share/uv/python/*/bin/python3.14")))
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def payload(text: str = TEXT, platform: str = "telegram", session: str = "sess-1") -> dict:
    return {
        "hook_event_name": "post_llm_call",
        "tool_name": None,
        "tool_input": None,
        "session_id": session,
        "cwd": "/tmp",
        "profile": "default",
        "extra": {"platform": platform, "assistant_response": text},
    }


class AdapterCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="voice-adapter-test-"))
        self.home = self.tmp / "hermes"
        self.fake_user = self.tmp / "user"
        self.home.mkdir()
        self.fake_user.mkdir()
        self.receipt = self.tmp / "receipt.jsonl"
        self.relay = self.tmp / "stub-relay"
        self.relay.write_text(STUB)
        self.relay.chmod(self.relay.stat().st_mode | stat.S_IXUSR)
        self.log = self.home / "audio_cache" / "hermes-voice" / "voice.log"
        # default fixtures use the active speaker lane; the missing-speaker case
        # removes this sentinel explicitly (see test_missing_speaker_refuses).
        self.speaker = self.home / "hermes-voice.speaker"
        self.speaker.touch()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **overrides: str) -> dict:
        env = os.environ.copy()
        env.pop("HERMES_DIR", None)
        env.pop("HERMES_VOICE_REAL", None)
        env.update({
            "HERMES_HOME": str(self.home),
            "HERMES_VOICE_RELAY": str(self.relay),
            "STUB_RECEIPT": str(self.receipt),
            "STUB_DELAY": "0.05",
            "HOME": str(self.fake_user),
        })
        env.update(overrides)
        return env

    def run_adapter(self, body, env: dict | None = None, timeout: float = 15) -> tuple[subprocess.CompletedProcess, float]:
        raw = body if isinstance(body, str) else json.dumps(body)
        start = time.monotonic()
        proc = subprocess.run(
            [sys.executable, str(ADAPTER)],
            input=raw.encode(),
            capture_output=True,
            timeout=timeout,
            env=env or self.env(),
        )
        return proc, time.monotonic() - start

    def wait_receipts(self, timeout: float = 6.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.receipt.exists() and self.receipt.stat().st_size:
                lines = [ln for ln in self.receipt.read_text().splitlines() if ln.strip()]
                if lines:
                    return [json.loads(ln) for ln in lines]
            time.sleep(0.05)
        return []

    def log_text(self) -> str:
        return self.log.read_text() if self.log.exists() else ""

    # 1. the old artifact must fail on the production 3.14 bootstrap
    def test_legacy_313_shim_fails_under_314(self) -> None:
        interp = python314()
        if not interp:
            self.skipTest("no CPython 3.14 interpreter available for the failure proof")
        probe = subprocess.run(
            [interp, "-c", "import sys;print('%d.%d' % sys.version_info[:2])"],
            capture_output=True, text=True, timeout=10,
        )
        if probe.stdout.strip() != "3.14":
            self.skipTest(f"{interp} is not CPython 3.14 ({probe.stdout.strip() or probe.stderr.strip()})")
        shim = self.tmp / "hermes_voice_legacy.py"
        shim.write_text(LEGACY_SHIM)
        proc = subprocess.run([interp, str(shim)], input=b"{}", capture_output=True, timeout=10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"cpython-313", proc.stderr)
        self.assertIn(b"3.14", proc.stderr)

    # 2. the replacement imports and runs on both interpreters
    def test_adapter_portable_on_313_and_314(self) -> None:
        interpreters = [sys.executable]
        if python314():
            interpreters.append(python314())
        for interp in interpreters:
            proc = subprocess.run([interp, str(ADAPTER), "--self-check"], capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["portable"])
            self.assertIn(".", data["python"])

    # 3. exact payload extraction (extra.assistant_response), seat env, one route
    def test_payload_extra_seat_and_single_route(self) -> None:
        proc, _ = self.run_adapter(payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        receipts = self.wait_receipts()
        self.assertEqual(len(receipts), 1, "expected exactly one relay invocation")
        self.assertEqual(receipts[0]["env_agent"], "hermes")
        self.assertEqual(json.loads(receipts[0]["stdin"]), {"tool_input": {"text": TEXT}})
        self.assertIn("RELAY-SUBMITTED", self.log_text())
        self.assertNotIn("ROUTED", self.log_text())
        self.assertIn("session=sess-1", self.log_text())

    # 4. the live 05:43 regression: exact NO_REPLY must never reach the relay
    def test_exact_no_reply_suppresses_speech(self) -> None:
        proc, _ = self.run_adapter(payload(text="NO_REPLY"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), b"{}")
        time.sleep(0.6)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertIn("SKIP no-reply", self.log_text())

    def test_whitespace_wrapped_no_reply_suppresses_speech(self) -> None:
        self.run_adapter(payload(text="  NO_REPLY\n"))
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertIn("SKIP no-reply", self.log_text())

    # 5. non-Telegram turns never speak
    def test_non_telegram_skip(self) -> None:
        self.run_adapter(payload(platform="discord"))
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertIn("SKIP non-telegram platform=discord", self.log_text())

    # 6. empty and malformed input skip with explicit reasons
    def test_empty_and_malformed_skip(self) -> None:
        proc, _ = self.run_adapter(payload(text=""))
        self.assertEqual(proc.returncode, 0)
        proc, _ = self.run_adapter("{not json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        text = self.log_text()
        self.assertIn("SKIP empty-or-missing-text", text)
        self.assertIn("SKIP malformed-json", text)

    # 7. a fresh owned mute is honoured
    def test_fresh_off_sentinel_honoured(self) -> None:
        (self.home / "hermes-voice.off").touch()
        self.run_adapter(payload())
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertIn("SKIP off", self.log_text())

    # 8. only a >6h owned mute expires, and it logs
    def test_stale_off_sentinel_expires_after_six_hours(self) -> None:
        off = self.home / "hermes-voice.off"
        off.touch()
        old = time.time() - 7 * 3600
        os.utime(off, (old, old))
        self.run_adapter(payload())
        self.assertEqual(len(self.wait_receipts()), 1)
        self.assertFalse(off.exists())
        self.assertTrue(list(self.home.glob("hermes-voice.off.expired-*")))
        self.assertIn("EXPIRED mute after", self.log_text())

    # 9. speaker sentinel keeps Lane B semantics
    def test_speaker_sentinel_lane(self) -> None:
        (self.home / "hermes-voice.speaker").touch()
        self.run_adapter(payload())
        self.assertEqual(len(self.wait_receipts()), 1)
        self.assertIn("RELAY-SUBMITTED lane=speaker", self.log_text())

    # 10. a missing relay is an explicit nonzero failure, never a silent drop
    def test_missing_relay_fails_loudly(self) -> None:
        env = self.env(HERMES_VOICE_RELAY=str(self.tmp / "does-not-exist"))
        proc, _ = self.run_adapter(payload(), env=env)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b"relay missing or not executable", proc.stderr)

    # 11. profile paths come from HERMES_HOME, not the real ~/.hermes
    def test_profile_paths_use_hermes_home(self) -> None:
        real_home = self.fake_user / ".hermes"
        real_home.mkdir()
        (real_home / "hermes-voice.off").touch()
        self.run_adapter(payload())
        self.assertEqual(len(self.wait_receipts()), 1, "real ~/.hermes mute must not leak into the profile")
        self.assertTrue(self.log.is_file())
        self.assertFalse((real_home / "audio_cache").exists())

    # 12. hook returns long before a slow relay finishes, with no inherited pipes
    def test_detaches_fast_and_closes_inherited_pipes(self) -> None:
        env = self.env(STUB_DELAY="2.5")
        proc, elapsed = self.run_adapter(payload(), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), b"{}")
        self.assertLess(elapsed, 2.0, f"adapter blocked for {elapsed:.2f}s")
        self.assertEqual(len(self.wait_receipts(timeout=8.0)), 1)
        self.assertLess(elapsed, 2.0)

    # 13. the guard expires the stale mute and execs the portable adapter
    def test_guard_expires_mute_and_execs_adapter(self) -> None:
        hooks = self.home / "agent-hooks"
        hooks.mkdir()
        shutil.copy2(ADAPTER, hooks / "hermes_voice.py")
        off = self.home / "hermes-voice.off"
        off.touch()
        old = time.time() - 7 * 3600
        os.utime(off, (old, old))
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(payload()).encode(),
            capture_output=True,
            timeout=15,
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.wait_receipts()), 1)
        self.assertFalse(off.exists())
        guard_log = self.home / "audio_cache" / "hermes-voice" / "voice-guard.log"
        self.assertIn("GUARD expired hermes-voice.off", guard_log.read_text())

    def test_guard_honours_fresh_mute_and_still_execs(self) -> None:
        hooks = self.home / "agent-hooks"
        hooks.mkdir()
        shutil.copy2(ADAPTER, hooks / "hermes_voice.py")
        (self.home / "hermes-voice.off").touch()
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(payload()).encode(),
            capture_output=True,
            timeout=15,
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        guard_log = self.home / "audio_cache" / "hermes-voice" / "voice-guard.log"
        self.assertIn("GUARD mute honoured", guard_log.read_text())


    # 14. no speaker sentinel: the bubble lane is unsupported, so refuse loudly
    #     and never hand unsolicited audio to the relay
    def test_missing_speaker_refuses_and_never_routes(self) -> None:
        self.speaker.unlink()
        proc, _ = self.run_adapter(payload())
        self.assertNotEqual(proc.returncode, 0, "unsupported mode must be nonzero")
        self.assertIn(b"telegram-bubble-unsupported", proc.stderr)
        time.sleep(0.6)
        self.assertEqual(self.wait_receipts(timeout=0.2), [], "no relay receipt without a mode")
        text = self.log_text()
        self.assertIn("telegram-bubble-unsupported", text)
        self.assertNotIn("RELAY-SUBMITTED", text)

    # 15. a symlink mute is not owned: honoured, never renamed, never spoken
    def test_symlink_mute_honoured(self) -> None:
        target = self.tmp / "mute-target"
        target.touch()
        off = self.home / "hermes-voice.off"
        os.symlink(target, off)
        old = time.time() - 7 * 3600
        os.utime(target, (old, old))
        os.utime(off, (old, old), follow_symlinks=False)
        proc, _ = self.run_adapter(payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertTrue(off.is_symlink(), "symlink mute must never be renamed")
        self.assertIn("SKIP off", self.log_text())
        self.assertEqual(list(self.home.glob("hermes-voice.off.expired-*")), [])

    # 16. a dangling symlink is still a mute (lexists, not exists)
    def test_dangling_symlink_mute_honoured(self) -> None:
        off = self.home / "hermes-voice.off"
        os.symlink(self.tmp / "nowhere-at-all", off)
        proc, _ = self.run_adapter(payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertTrue(off.is_symlink())
        self.assertIn("SKIP off", self.log_text())

    # 17. a non-empty mute file is not an owned sentinel: honoured, not archived
    def test_nonempty_mute_honoured(self) -> None:
        off = self.home / "hermes-voice.off"
        off.write_text("deliberate mute note\n")
        old = time.time() - 7 * 3600
        os.utime(off, (old, old))
        self.run_adapter(payload())
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])
        self.assertTrue(off.exists())
        self.assertEqual(off.read_text(), "deliberate mute note\n")
        self.assertIn("SKIP off", self.log_text())

    # 18. a foreign-owner mute is honoured (deterministic, no sudo needed)
    def test_foreign_owner_mute_not_expirable(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("hermes_voice_mod", ADAPTER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        off = self.home / "hermes-voice.off"
        off.touch()
        old = time.time() - 7 * 3600
        os.utime(off, (old, old))
        expirable, reason = mod.mute_expirable(off, euid=os.geteuid() + 12345)
        self.assertFalse(expirable)
        self.assertEqual(reason, "foreign-owner")
        expirable, _ = mod.mute_expirable(off)
        self.assertTrue(expirable)

    # 19. an existing archive target is never overwritten
    def test_expiry_archive_collision_preserves_both(self) -> None:
        off = self.home / "hermes-voice.off"
        off.touch()
        old = time.time() - 7 * 3600
        os.utime(off, (old, old))
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(old))
        target = self.home / f"hermes-voice.off.expired-{stamp}"
        target.write_text("earlier archive\n")
        proc, _ = self.run_adapter(payload())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [], "mute stands when the archive exists")
        self.assertTrue(off.exists())
        self.assertEqual(target.read_text(), "earlier archive\n")

    # 20. the guard applies the same owned-mute rule (symlink stays honoured)
    def test_guard_honours_symlink_mute(self) -> None:
        hooks = self.home / "agent-hooks"
        hooks.mkdir()
        shutil.copy2(ADAPTER, hooks / "hermes_voice.py")
        target = self.tmp / "guard-mute-target"
        target.touch()
        off = self.home / "hermes-voice.off"
        os.symlink(target, off)
        old = time.time() - 7 * 3600
        os.utime(target, (old, old))
        os.utime(off, (old, old), follow_symlinks=False)
        proc = subprocess.run(
            [sys.executable, str(GUARD)],
            input=json.dumps(payload()).encode(),
            capture_output=True,
            timeout=15,
            env=self.env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(off.is_symlink())
        guard_log = self.home / "audio_cache" / "hermes-voice" / "voice-guard.log"
        self.assertIn("GUARD mute honoured", guard_log.read_text())
        time.sleep(0.4)
        self.assertEqual(self.wait_receipts(timeout=0.2), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
