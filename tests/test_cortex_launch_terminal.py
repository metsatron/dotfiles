"""Point 3: terminal selection, desktop-session discovery and the named tmux adapter."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cortex_launch_testlib as tl  # noqa: E402
from test_cortex_launch_run import RunFixture  # noqa: E402


class TerminalAdapters(RunFixture):
    def test_standard_kitty_is_preferred_when_more_than_one_terminal_exists(self):
        tl.install_fake_terminal(self.bin, "xfce4-terminal")
        result = self.run_cli("run", "ok", "fixture-client")
        self.assertEqual(result.returncode, 0, result.stderr)
        logs = tl.terminal_log(self.term_log)
        self.assertEqual(logs[0]["program"], "kitty")
        self.assertEqual(logs[0]["argv"][0], "--directory")

    def test_it_uses_xfce4_terminal_when_kitty_is_not_installed(self):
        (self.bin / "kitty").unlink()
        tl.install_fake_terminal(self.bin, "xfce4-terminal")
        result = self.run_cli("run", "ok", "fixture-client")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["exit_code"], 0)
        logs = tl.terminal_log(self.term_log)
        self.assertEqual(logs[0]["program"], "xfce4-terminal")
        self.assertIn("--working-directory", logs[0]["argv"])
        self.assertIn("-x", logs[0]["argv"])

    def test_desktop_session_is_discovered_from_a_live_process_when_ssh_has_no_display(self):
        proc = self.scan / "4321"
        proc.mkdir()
        (proc / "comm").write_text("xfce4-panel\n")
        (proc / "environ").write_bytes(
            b"DISPLAY=:77\x00XAUTHORITY=/tmp/fake-xauthority\x00"
            b"DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/fake-bus\x00"
            b"SECRET_TOKEN=must-not-be-copied\x00"
        )
        env = self.env()
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["exit_code"], 0)
        logs = tl.terminal_log(self.term_log)
        self.assertEqual(logs[0]["display"], ":77")

    def test_a_non_desktop_process_does_not_count_as_a_session(self):
        proc = self.scan / "999"
        proc.mkdir()
        (proc / "comm").write_text("sleep\n")
        (proc / "environ").write_bytes(b"DISPLAY=:88\x00")
        env = self.env()
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no desktop session", result.stderr)
        self.assertFalse(self.term_log.exists())
        self.assertEqual(tl.receipts(self.receipts()), [])

    def test_local_no_display_refuses_without_guessing_from_live_desktop_processes(self):
        proc = self.scan / "4321"
        proc.mkdir()
        (proc / "comm").write_text("xfce4-panel\n")
        (proc / "environ").write_bytes(b"DISPLAY=:77\x00")
        env = self.env(CORTEX_LAUNCH_SESSION_SCAN=None)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no desktop session", result.stderr)
        self.assertFalse(self.term_log.exists())
        self.assertEqual(tl.receipts(self.receipts()), [])

    def test_tmux_adapter_starts_a_named_session_without_a_desktop(self):
        tl.install_fake_tmux(self.bin)
        tmux_log = self.tmp / "tmux.log"
        env = self.env(CORTEX_LAUNCH_TEST_TMUX_LOG=tmux_log)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", "--adapter", "tmux", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["exit_code"], 0)
        self.assertFalse(self.term_log.exists())
        records = tl.log_records(tmux_log)
        self.assertEqual(len(records), 1)
        args = records[0]["argv"]
        self.assertEqual(args[0], "new-session")
        self.assertIn("-d", args)
        self.assertIn("-s", args)
        session = args[args.index("-s") + 1]
        self.assertRegex(session, r"^cortex-launch-ok-\d{8}T\d{6}Z-\d+$")
        self.assertIn("-c", args)
        self.assertEqual(args[args.index("-c") + 1], str(self.work))
        self.assertIn("__run", args)

    def test_tmux_adapter_can_be_selected_by_environment(self):
        tl.install_fake_tmux(self.bin)
        tmux_log = self.tmp / "tmux-env.log"
        env = self.env(CORTEX_LAUNCH_TEST_TMUX_LOG=tmux_log,
                       CORTEX_LAUNCH_ADAPTER="tmux")
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(tl.log_records(tmux_log)), 1)

    def test_tmux_adapter_refuses_clearly_when_tmux_is_missing(self):
        env = self.env()
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", "--adapter", "tmux", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tmux", result.stderr)
        self.assertEqual(tl.receipts(self.receipts()), [])

    def test_no_desktop_is_a_refusal_and_never_a_silent_tmux_fallback(self):
        tl.install_fake_tmux(self.bin)
        tmux_log = self.tmp / "tmux-fallback.log"
        env = self.env(CORTEX_LAUNCH_TEST_TMUX_LOG=tmux_log)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        result = self.run_cli("run", "ok", "fixture-client", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no desktop session", result.stderr)
        self.assertFalse(tmux_log.exists())
        self.assertFalse(self.term_log.exists())

    def test_desktop_adapter_refuses_when_no_supported_terminal_exists(self):
        empty = self.tmp / "empty-bin"
        empty.mkdir()
        env = self.env(PATH=str(empty))
        result = tl.run([sys.executable, tl.CLI, "run", "ok", "fixture-client"], env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no supported terminal found", result.stderr)
        self.assertEqual(tl.receipts(self.receipts()), [])


if __name__ == "__main__":
    unittest.main()
