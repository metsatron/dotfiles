#!/usr/bin/env python3
"""The upstream watch is quiet when upstream matches the pin, notifies once per new upstream, never on failure."""
import hashlib
import json
import os
import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[5]
CHECK = ROOT / "all/.local/bin/claude-telegram-plugin-upstream-check"
PRISTINE = b"// pristine server.ts\n"
UPSTREAM_MD = f"""# UPSTREAM
- Plugin version: 0.0.7 (package.json says 0.0.1, plugin.json says 0.0.7)
- Pristine server.ts sha256: {hashlib.sha256(PRISTINE).hexdigest()}
"""


class UpstreamCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.tmp.name)
        self.up = self.dir / "upstream"
        (self.up / ".claude-plugin").mkdir(parents=True)
        (self.dir / "UPSTREAM.md").write_text(UPSTREAM_MD)
        self.publish("0.0.7", PRISTINE)

    def tearDown(self):
        self.tmp.cleanup()

    def publish(self, version, server):
        (self.up / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "telegram", "version": version}))
        (self.up / "server.ts").write_bytes(server)

    def run_check(self, *args, state=None, extra=None):
        env = {**os.environ,
               "TELEGRAM_PLUGIN_UPSTREAM_BASE": self.up.as_uri(),
               "TELEGRAM_FORK_UPSTREAM_MD": str(self.dir / "UPSTREAM.md"),
               "TELEGRAM_PLUGIN_UPSTREAM_STATE": str(state or self.dir / "state.json"),
               "CLAUDE_IDLE_ALERT_STATE_DIR": str(self.dir / "no-such-telegram-dir"),
               "TELEGRAM_STATE_DIR": "", **(extra or {})}
        return subprocess.run([str(CHECK), *args], capture_output=True, text=True, env=env)

    def test_help_has_no_side_effect(self):
        result = self.run_check("--help")
        self.assertEqual(result.returncode, 0)
        self.assertFalse((self.dir / "state.json").exists())

    def test_matching_upstream_is_quiet(self):
        result = self.run_check("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("matches the fork's pin", result.stdout)
        self.assertNotIn("would notify", result.stdout)

    def test_new_upstream_is_announced_with_versions(self):
        self.publish("0.0.8", b"// new upstream\n")
        result = self.run_check("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would notify: New official Telegram plugin: version 0.0.8", result.stdout)
        self.assertIn("built on 0.0.7", result.stdout)

    def test_same_version_with_changed_server_is_announced(self):
        self.publish("0.0.7", b"// silently changed\n")
        self.assertIn("would notify", self.run_check("--dry-run").stdout)

    def test_already_notified_upstream_is_quiet(self):
        server = b"// new upstream\n"
        self.publish("0.0.8", server)
        state = self.dir / "state.json"
        state.write_text(json.dumps({"notified_sha": hashlib.sha256(server).hexdigest()}))
        result = self.run_check("--dry-run", state=state)
        self.assertIn("already notified", result.stdout)

    def test_no_route_is_a_failure_and_records_nothing(self):
        self.publish("0.0.8", b"// new upstream\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no operator alert route", result.stderr)
        self.assertFalse((self.dir / "state.json").exists())

    def failing_route(self):
        # A real route whose Telegram API is unreachable: every send fails (HelmDuctor's REVISE on 2756d85c2).
        route = self.dir / "telegram-test"
        route.mkdir()
        (route / ".env").write_text("TELEGRAM_BOT_TOKEN=0:not-a-real-token\n")
        (route / "access.json").write_text(json.dumps({"allowFrom": ["1"]}))
        return {"CLAUDE_IDLE_ALERT_STATE_DIR": str(route), "OPERATOR_ALERT_API_BASE": "http://127.0.0.1:9",
                "CLAUDE_IDLE_ALERT_LEDGER": str(self.dir / "alerts.jsonl")}

    def test_failed_delivery_records_nothing_and_the_next_run_notifies_again(self):
        self.publish("0.0.8", b"// new upstream\n")
        extra = self.failing_route()
        first = self.run_check(extra=extra)
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("not delivered", first.stderr)
        self.assertFalse((self.dir / "state.json").exists())
        second = self.run_check(extra=extra)
        self.assertNotIn("already notified", second.stdout)
        self.assertIn("not delivered", second.stderr)

    def test_fetch_failure_never_notifies(self):
        (self.up / "server.ts").unlink()
        result = self.run_check("--dry-run")
        self.assertEqual(result.returncode, 1)
        self.assertIn("check failed", result.stderr)
        self.assertNotIn("would notify", result.stdout)

    def test_cron_apply_dry_run_names_the_alert_route(self):
        apply = ROOT / "all/.local/bin/claude-telegram-plugin-upstream-cron-apply"
        host = subprocess.run(["hostname"], capture_output=True, text=True).stdout.strip()
        result = subprocess.run([str(apply), "--host", host, "--dry-run"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLAUDE_IDLE_ALERT_STATE_DIR=", result.stdout)
        self.assertIn("claude-telegram-plugin-upstream-check", result.stdout)


if __name__ == "__main__":
    unittest.main()
