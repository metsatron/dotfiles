#!/usr/bin/env python3
"""The upstream watch is quiet when upstream matches the pin, notifies once per new upstream, never on failure."""
import hashlib
import json
import os
import pathlib
import secrets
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
        # A dead Bot API endpoint for EVERY run: a file URI inside the temp
        # dir that does not exist, so every send fails with no network
        # access at all.  Chosen at runtime -- this repo is public, so no
        # network address, token shape or chat id is ever committed.
        self.dead_base = (self.dir / "no-such-bot-api").as_uri()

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
               "TELEGRAM_STATE_DIR": "",
               # Safety law: no test run may reach a real Telegram API or write
               # a real ledger; both are pinned to the dead endpoint / temp dir.
               "OPERATOR_ALERT_API_BASE": self.dead_base,
               "CLAUDE_IDLE_ALERT_LEDGER": str(self.dir / "alerts.jsonl"), **(extra or {})}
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
        state.write_text(json.dumps({"notified_sha": hashlib.sha256(server).hexdigest(),
                                      "notified_version": "0.0.8"}))
        result = self.run_check("--dry-run", state=state)
        self.assertIn("already notified", result.stdout)

    def test_old_format_state_with_version_key_is_still_quiet(self):
        # State written before 866cbed6f stored the version under the key
        # "version"; reading only "notified_version" would send one duplicate
        # notice after upgrade (Codex review of 866cbed6f).
        server = b"// new upstream\n"
        self.publish("0.0.8", server)
        state = self.dir / "state.json"
        state.write_text(json.dumps({"notified_sha": hashlib.sha256(server).hexdigest(),
                                      "version": "0.0.8"}))
        result = self.run_check("--dry-run", state=state)
        self.assertIn("already notified", result.stdout)
        self.assertNotIn("would notify", result.stdout)

    def test_two_version_only_releases_each_notify(self):
        # server.ts never changes; only plugin.json's version bumps, twice.
        # Each release must notify: the dedupe key is the (version, sha)
        # pair, not the sha alone (Codex review of c96718033, high).
        state = self.dir / "state.json"
        self.publish("0.0.8", PRISTINE)
        first = self.run_check("--dry-run", state=state)
        self.assertIn("would notify: New official Telegram plugin: version 0.0.8", first.stdout)
        state.write_text(json.dumps({"notified_sha": hashlib.sha256(PRISTINE).hexdigest(),
                                      "notified_version": "0.0.8"}))
        self.assertIn("already notified", self.run_check("--dry-run", state=state).stdout)
        self.publish("0.0.9", PRISTINE)  # second release changes only the version
        second = self.run_check("--dry-run", state=state)
        self.assertIn("would notify: New official Telegram plugin: version 0.0.9", second.stdout)
        self.assertNotIn("already notified", second.stdout)

    def test_no_route_is_a_failure_and_records_nothing(self):
        self.publish("0.0.8", b"// new upstream\n")
        result = self.run_check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no operator alert route", result.stderr)
        self.assertFalse((self.dir / "state.json").exists())

    def failing_route(self):
        # A real route whose Telegram API is unreachable: every send fails
        # (HelmDuctor's REVISE on 2756d85c2).  Token and chat id are generated
        # at runtime -- this repo is public, so no token-shaped fixture, chat
        # id or network address is committed; the API base stays pinned to the
        # dead endpoint from setUp.
        route = self.dir / "telegram-test"
        route.mkdir()
        token = f"{secrets.randbelow(10 ** 9)}:{secrets.token_hex(16)}"
        (route / ".env").write_text(f"TELEGRAM_BOT_TOKEN={token}\n")
        chat = str(secrets.randbelow(9 * 10 ** 8) + 10 ** 8)
        (route / "access.json").write_text(json.dumps({"allowFrom": [chat]}))
        return {"CLAUDE_IDLE_ALERT_STATE_DIR": str(route)}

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
