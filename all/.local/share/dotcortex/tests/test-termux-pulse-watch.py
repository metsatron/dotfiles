#!/usr/bin/env python3
"""termux-pulse-watch: clear a dead daemon's pid file, restart a daemon that stops answering, never loop on restarts.

2026-11-26: a stale pid file kept the phone's pulseaudio from starting for an hour and no voice played.
"""
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[5] / "termux/.local/bin/termux-pulse-watch"


class PulseWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.rundir = root / "run"
        self.rundir.mkdir()
        self.stale = root / "stale"
        self.calls = root / "calls"
        self.answer = root / "answer"
        self.pactl = root / "pactl"
        self.pactl.write_text(f"#!/bin/bash\n[ -e {self.answer} ]\n")
        self.sv = root / "sv"
        self.sv.write_text(f"#!/bin/bash\necho \"$@\" >> {self.calls}\n")
        for fake in (self.pactl, self.sv):
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *args, **extra):
        env = {
            "PATH": os.environ["PATH"], "HOME": self.tmp.name,
            "PULSE_WATCH_RUNDIR": str(self.rundir), "PULSE_WATCH_PACTL": str(self.pactl),
            "PULSE_WATCH_SV": str(self.sv), "PULSE_WATCH_TIMEOUT": shutil.which("timeout"), "PULSE_WATCH_STALE_DIR": str(self.stale),
            "PULSE_WATCH_INTERVAL": "0", "PULSE_WATCH_SETTLE": "0", **extra,
        }
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)

    def restarts(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def dead_pid(self):
        process = subprocess.Popen(["true"])
        process.wait()
        return process.pid

    def test_a_pid_file_with_no_answering_daemon_is_moved_aside_not_deleted(self):
        (self.rundir / "pid").write_text(f"{self.dead_pid()}\n")
        (self.rundir / "native").write_text("")
        self.run_script("--clear-stale")
        self.assertFalse((self.rundir / "pid").exists())
        self.assertFalse((self.rundir / "native").exists())
        kept = sorted(p.name for d in self.stale.iterdir() for p in d.iterdir())
        self.assertEqual(kept, ["native", "pid"])

    def test_a_pid_file_of_an_answering_daemon_is_left_alone(self):
        self.answer.write_text("")
        (self.rundir / "pid").write_text("16722\n")
        self.run_script("--clear-stale")
        self.assertTrue((self.rundir / "pid").exists())

    def live_pulseaudio(self):
        # a real process whose /proc/<pid>/comm reads "pulseaudio"
        binary = pathlib.Path(self.tmp.name) / "pulseaudio"
        shutil.copy(shutil.which("sleep"), binary)
        return subprocess.Popen([str(binary), "30"])

    def test_a_reused_pid_held_by_another_program_is_cleared(self):
        other = subprocess.Popen(["sleep", "30"])
        try:
            (self.rundir / "pid").write_text(f"{other.pid}\n")
            result = self.run_script("--clear-stale")
            self.assertFalse((self.rundir / "pid").exists())
            self.assertIn("not pulseaudio: clearing", result.stdout)
        finally:
            other.kill()
            other.wait()

    def test_a_restart_says_whether_the_daemon_came_back(self):
        result = self.run_script(PULSE_WATCH_LOOPS="3")
        self.assertIn("still not answering after restart", result.stdout)
        self.answer.write_text("")
        self.sv.write_text(f"#!/bin/bash\necho \"$@\" >> {self.calls}\n")
        self.answer.unlink()
        recover = pathlib.Path(self.tmp.name) / "sv-recover"
        recover.write_text(f"#!/bin/bash\necho \"$@\" >> {self.calls}\ntouch {self.answer}\n")
        recover.chmod(0o755)
        result = self.run_script(PULSE_WATCH_LOOPS="3", PULSE_WATCH_SV=str(recover))
        self.assertIn("answering again after restart", result.stdout)

    def test_a_move_that_fails_is_logged_not_silent(self):
        (self.rundir / "pid").write_text(f"{self.dead_pid()}\n")
        self.stale.mkdir()
        self.stale.chmod(0o500)  # the destination cannot be created
        try:
            result = self.run_script("--clear-stale")
        finally:
            self.stale.chmod(0o700)
        if os.access(self.stale, os.W_OK) and os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.assertIn("could not move", result.stdout + result.stderr)

    def test_a_pid_file_naming_a_live_process_is_not_cleared(self):
        live = self.live_pulseaudio()
        try:
            (self.rundir / "pid").write_text(f"{live.pid}\n")
            (self.rundir / "native").write_text("")
            result = self.run_script("--clear-stale")
            self.assertEqual(result.returncode, 0)
            self.assertTrue((self.rundir / "pid").exists())
            self.assertTrue((self.rundir / "native").exists())
            self.assertFalse(self.stale.exists())
            self.assertIn("not clearing", result.stdout)
        finally:
            live.kill()
            live.wait()

    def test_the_default_tools_are_absolute_paths_under_prefix(self):
        self.assertIn('PACTL="${PULSE_WATCH_PACTL:-$PREFIX/bin/pactl}"', SCRIPT.read_text())
        self.assertIn('SV="${PULSE_WATCH_SV:-$PREFIX/bin/sv}"', SCRIPT.read_text())
        self.assertIn('TIMEOUT_BIN="${PULSE_WATCH_TIMEOUT:-$PREFIX/bin/timeout}"', SCRIPT.read_text())

    def test_nothing_to_clear_changes_nothing(self):
        result = self.run_script("--clear-stale")
        self.assertEqual(result.returncode, 0)
        self.assertFalse(self.stale.exists())

    def test_three_failed_checks_restart_the_daemon_once(self):
        self.run_script(PULSE_WATCH_LOOPS="3")
        self.assertEqual(self.restarts(), ["restart pulseaudio"])

    def test_two_failed_checks_do_not_restart(self):
        self.run_script(PULSE_WATCH_LOOPS="2")
        self.assertEqual(self.restarts(), [])

    def test_a_daemon_that_never_recovers_is_not_restarted_in_a_loop(self):
        result = self.run_script(PULSE_WATCH_LOOPS="12")
        self.assertEqual(self.restarts(), ["restart pulseaudio"])
        self.assertIn("restart held", result.stdout)

    def test_an_answering_daemon_is_never_restarted(self):
        self.answer.write_text("")
        self.run_script(PULSE_WATCH_LOOPS="10")
        self.assertEqual(self.restarts(), [])

    def test_help_and_unknown_flags_have_no_side_effect(self):
        self.assertEqual(self.run_script("--help").returncode, 0)
        self.assertEqual(self.run_script("--bogus").returncode, 2)
        self.assertEqual(self.restarts(), [])


if __name__ == "__main__":
    unittest.main()
