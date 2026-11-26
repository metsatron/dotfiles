#!/usr/bin/env python3
"""termux-pulse-watch: clear a dead daemon's pid file, restart a daemon that stops answering, never loop on restarts.

2026-11-26: a stale pid file kept the phone's pulseaudio from starting for an hour and no voice played.
"""
import os
import pathlib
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
            "PULSE_WATCH_SV": str(self.sv), "PULSE_WATCH_STALE_DIR": str(self.stale),
            "PULSE_WATCH_INTERVAL": "0", **extra,
        }
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)

    def restarts(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_a_pid_file_with_no_answering_daemon_is_moved_aside_not_deleted(self):
        (self.rundir / "pid").write_text("16722\n")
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
