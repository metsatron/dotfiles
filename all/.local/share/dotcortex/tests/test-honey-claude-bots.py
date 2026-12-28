#!/usr/bin/env python3
"""Tests for the Honey Telegram Claude bot launchers and services (agents-bots-honey.org)."""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[5]
SHARE = ROOT / "all/.local/share/dotcortex/honey-claude"
BIN = SHARE / "bin"
OPENRC = SHARE / "openrc"
BOTS = {"opus": "claude-opus-4-8[1m]", "sonnet": "claude-sonnet-5-5[1m]", "haiku": "claude-haiku-5-5"}
PERSONAS = {"opus": "Bunta", "sonnet": "Sasuke", "haiku": "Shoukichi"}
PERSONA = {bot: name.lower() for bot, name in PERSONAS.items()}


class Home:
    def __init__(self, plugin_enabled=True, boundary=True, account=True, idle_hooks=True, manifests=True):
        self.plugin_enabled = plugin_enabled
        self.idle_hooks = idle_hooks
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.bin = Path(self.tmp.name) / "bin"
        self.xdg = Path(self.tmp.name) / "run"
        self.record = Path(self.tmp.name) / "record.json"
        for path in (self.home, self.bin, self.xdg):
            path.mkdir()
        (self.home / ".claude").mkdir()
        if account:
            (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "test-account"}}))
        # No ~/.claude/settings.json: the lane's claude-settings.json enables the plugin.
        # A disabled plugin, or settings without the idle hooks, is simulated by pointing the
        # preflights at a settings file that says so.
        self.settings = Path(self.tmp.name) / "settings.json"
        self.settings.write_text(json.dumps({"enabledPlugins": {"telegram@claude-plugins-official": plugin_enabled}}))
        plugin = self.home / ".claude/plugins/cache/claude-plugins-official/telegram/0.0.6"
        plugin.mkdir(parents=True)
        (plugin / ".mcp.json").write_text(json.dumps({"mcpServers": {"telegram": {"command": "bun"}}}))
        (plugin / "server.ts").write_text("")
        npm_bin = self.home / ".npm-global/bin"
        npm_bin.mkdir(parents=True)
        self.script(npm_bin / "bun", "exit 0\n")
        for warm in ("claude-warm", "mailcortex-claude-warm"):
            self.script(self.bin / warm, (
                "import json, os, sys\n"
                f"json.dump({{'argv': sys.argv[1:], 'cwd': os.getcwd(), 'pid': os.getpid(),"
                " 'warm': os.path.basename(sys.argv[0]), 'wake': os.environ.get('MAILCORTEX_CLAUDE_WAKE'),"
                " 'wake_reply_chat': os.environ.get('MAILCORTEX_WAKE_REPLY_CHAT'),"
                " 'agent': os.environ.get('CLAUDE_WARM_HERDR_AGENT'),"
                " 'state': os.environ.get('TELEGRAM_STATE_DIR'), 'path': os.environ['PATH'],"
                " 'token_file': os.environ.get('MAILCORTEX_TAILNET_TOKEN_FILE'),"
                " 'manifest': os.environ.get('SO_APPROVAL_KIKIN_MANIFEST'),"
                " 'guard': {k: v for k, v in os.environ.items() if k.startswith('CLAUDE_WARM_PRESERVATION_')}},"
                f" open({str(self.record)!r}, 'w'))\n"), shebang="#!/usr/bin/env python3\n")
        for bot in BOTS:
            state = self.home / f".claude/channels/telegram-{bot}"
            state.mkdir(parents=True)
            (state / ".env").write_text("TELEGRAM_BOT_TOKEN=dummy-test-value\n")
            work = self.home / "honey-work" / bot
            work.mkdir(parents=True)
            if boundary:
                (work / "CLAUDE.md").write_text((SHARE / f"CLAUDE.{bot}.md").read_text())
        if manifests:
            config = self.home / ".config/dotcortex"
            config.mkdir(parents=True)
            for persona in PERSONA.values():
                (config / f"claude-approval-{persona}.honey.local.json").write_text("{}\n")

    @staticmethod
    def script(path, body, shebang="#!/bin/sh\n"):
        path.write_text(shebang + body)
        path.chmod(0o755)

    def run(self, bot, *args, extra_env=None):
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin",
               "XDG_RUNTIME_DIR": str(self.xdg)}
        env.update(extra_env or {})
        if not self.plugin_enabled or not self.idle_hooks:
            env["CLAUDE_SETTINGS_FILE"] = str(self.settings)
        return subprocess.run([str(BIN / f"honey-{bot}"), *args], capture_output=True,
                              text=True, env=env)

    def recorded(self):
        return json.loads(self.record.read_text())

    def close(self):
        self.tmp.cleanup()


class AlarmLeakGuard(unittest.TestCase):
    """Round 6 (test-alarm leak): these tests launch the Honey seats' warm
    launchers, whose claude-warm alarms page the operator through
    TELEGRAM_STATE_DIR / CLAUDE_IDLE_ALERT_STATE_DIR / CLAUDE_WARM_HERDR_AGENT
    inherited from the environment.  Every test clears them, ledgers locally
    into a temp file, and records any outward HTTP request; a cleanup asserts
    at the end that operator_alert sent nothing outward."""

    def setUp(self):
        super().setUp()
        self._alarm_env = mock.patch.dict(os.environ, {})
        self._alarm_env.start()
        self.addCleanup(self._alarm_env.stop)
        for var in ("TELEGRAM_STATE_DIR", "CLAUDE_IDLE_ALERT_STATE_DIR", "CLAUDE_WARM_HERDR_AGENT"):
            os.environ.pop(var, None)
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


class LauncherTests(AlarmLeakGuard):
    def test_each_bot_launches_its_telegram_warm_session(self):
        box = Home()
        try:
            agents = set()
            for bot, model in BOTS.items():
                result = box.run(bot, "--telegram")
                self.assertEqual(result.returncode, 0, result.stderr)
                rec = box.recorded()
                self.assertEqual(rec["argv"], ["--model", model, "--permission-mode", "acceptEdits",
                                               "--allowedTools=mcp__plugin_telegram_telegram",
                                               "--settings=" + str(SHARE / "lib") + "/../claude-settings.json",
                                               "--channels", "plugin:telegram@claude-plugins-official"])
                self.assertEqual(rec["cwd"], str(box.home / "honey-work" / bot))
                self.assertEqual(rec["state"], str(box.home / f".claude/channels/telegram-{bot}"))
                self.assertEqual(rec["agent"], f"honey-{bot}-bot")
                self.assertEqual(rec["wake_reply_chat"], "YOUR_TELEGRAM_CHAT_ID")
                # R-0094: each seat's launcher names its own tailnet key file.
                self.assertEqual(rec["token_file"], str(box.home / (".config/mailcortex/tailnet-token-" + bot)))
                # R-0115/R-0117: and its own approval manifest, so its approvals carry its own seat.
                self.assertEqual(rec["manifest"], str(box.home / ".config/dotcortex"
                                                      / f"claude-approval-{PERSONA[bot]}.honey.local.json"))
                # All three seats launch through the mail-wake launcher, opted in.
                self.assertEqual((rec["warm"], rec["wake"]), ("mailcortex-claude-warm", "1"))
                self.assertIn(str(box.home / ".npm-global/bin"), rec["path"].split(":"))
                self.assertIn(str(ROOT / "all/.local/bin"), rec["path"].split(":"), "fleet bin of the lane checkout")
                self.assertTrue(rec["path"].startswith(str(box.bin)), "PATH must be appended to")
                pidfile = box.xdg / f"honey-{bot}.pid"
                self.assertEqual(pidfile.read_text().strip(), str(rec["pid"]))
                agents.add(rec["agent"])
            self.assertNotIn("honey-opus", agents, "collides with Honey's existing warm consort")
        finally:
            box.close()

    def test_wake_reply_chat_is_inherited_from_launch_environment(self):
        box = Home()
        try:
            result = box.run("opus", "--telegram", extra_env={"MAILCORTEX_WAKE_REPLY_CHAT": "YOUR_ENV_REPLY_CHAT"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(box.recorded()["wake_reply_chat"], "YOUR_ENV_REPLY_CHAT")
        finally:
            box.close()

    def test_wake_reply_chat_is_loaded_from_private_seat_file(self):
        box = Home()
        try:
            for bot in BOTS:
                config = box.home / f".config/mailcortex/wake-reply-{bot}.env"
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text("export MAILCORTEX_WAKE_REPLY_CHAT=YOUR_PRIVATE_REPLY_CHAT\n")
                config.chmod(0o600)
                result = box.run(bot, "--telegram")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(box.recorded()["wake_reply_chat"], "YOUR_PRIVATE_REPLY_CHAT")
        finally:
            box.close()

    def test_gillean_usage_guard_is_bound(self):
        import hashlib
        box = Home()
        try:
            result = box.run("sonnet", "--telegram")
            self.assertEqual(result.returncode, 0, result.stderr)
            guard = box.recorded()["guard"]
            self.assertEqual(len(guard), 18, sorted(guard))
            digest = "sha256:" + hashlib.sha256(b"test-account").hexdigest()
            self.assertEqual(guard["CLAUDE_WARM_PRESERVATION_ACCOUNT_HASH"], digest)
            self.assertEqual(guard["CLAUDE_WARM_PRESERVATION_AUTHORITY_IDENTITY"], "kikin-kushi")
            self.assertEqual(guard["CLAUDE_WARM_PRESERVATION_TELEMETRY_HOST"], "honey-metsatron")
            self.assertTrue(guard["CLAUDE_WARM_PRESERVATION_LEDGER_ROOT"].endswith("/claude-gillean"))
            self.assertTrue(guard["CLAUDE_WARM_PRESERVATION_BRIDGE"].endswith(
                "/skills-mirror/FORGE/bin/fleet-preservation"))
            self.assertNotIn("test-account", json.dumps(guard))
        finally:
            box.close()

    def test_guard_is_inert_but_bot_runs_before_login(self):
        box = Home(account=False)
        try:
            result = box.run("haiku", "--telegram")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("usage guard inert", result.stderr)
            self.assertEqual(box.recorded()["guard"], {})
        finally:
            box.close()

    def test_personas_in_identity_files(self):
        seats = {"opus": "bunta@honey.helm", "sonnet": "sasuke@kikin-kushi.helm", "haiku": "shoukichi@honey.helm"}
        for bot, name in PERSONAS.items():
            text = (SHARE / f"CLAUDE.{bot}.md").read_text()
            self.assertTrue(text.startswith(f"# CLAUDE.md - {name} (honey-{bot}, @honey_{bot}_bot, {BOTS[bot]})"))
            self.assertIn("## Identity", text)
            self.assertIn("# Honey boundary law", text)
            self.assertIn(name, (BIN / f"honey-{bot}").read_text())
            # R-0094: the mail section names this seat's own address and the whoami check.
            self.assertIn(f"Your seat is `{seats[bot]}`", text)
            self.assertIn(f"tailnet-token-{bot}", text)
            self.assertIn("run `/usr/local/share/dotcortex/DotCortex/all/.local/bin/mailcortex-remote whoami`; the server's answer is the truth", text)

    def test_plain_run_has_no_channel(self):
        box = Home()
        try:
            result = box.run("haiku")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(box.recorded()["argv"], ["--model", BOTS["haiku"]])
            self.assertEqual(box.recorded()["token_file"],
                             str(box.home / ".config/mailcortex/tailnet-token-haiku"))
        finally:
            box.close()

    def test_resume_reaches_the_warm_session_verbatim(self):
        # 2026-10-17: nurse-joy revive Bunta relaunches through --resume; the id
        # must reach claude-warm verbatim, on both the telegram and plain paths.
        box = Home()
        try:
            session = "31986914-a3a3-4f15-8e80-b807af207115"
            result = box.run("opus", "--telegram", "--resume", session)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = box.recorded()["argv"]
            self.assertIn("--resume", argv)
            self.assertEqual(argv[argv.index("--resume") + 1], session)
            result = box.run("haiku", "--resume=" + session)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = box.recorded()["argv"]
            self.assertEqual(argv[-2:], ["--resume", session])
        finally:
            box.close()

    def test_resume_refuses_a_malformed_id(self):
        # A relaunch that quietly started fresh would lose the live conversation.
        box = Home()
        try:
            for args in (("--resume", "not-a-session"), ("--resume",),
                         ("--resume", "12345678-1234-1234-1234-1234567890123")):
                result = box.run("opus", "--telegram", *args)
                self.assertNotEqual(result.returncode, 0, args)
                self.assertIn("--resume", result.stderr)
                self.assertFalse(box.record.exists())
        finally:
            box.close()

    def test_model_override(self):
        box = Home()
        try:
            env_run = subprocess.run([str(BIN / "honey-sonnet")], capture_output=True, text=True,
                                     env={"HOME": str(box.home), "PATH": f"{box.bin}:/usr/bin:/bin",
                                          "HONEY_SONNET_MODEL": "claude-sonnet-x"})
            self.assertEqual(env_run.returncode, 0, env_run.stderr)
            self.assertEqual(box.recorded()["argv"], ["--model", "claude-sonnet-x"])
        finally:
            box.close()

    def test_refuses_without_boundary_law(self):
        box = Home(boundary=False)
        try:
            result = box.run("opus", "--telegram")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("boundary law", result.stderr)
            self.assertFalse(box.record.exists())
        finally:
            box.close()

    def test_refuses_without_its_own_approval_manifest(self):
        # 7 Dec 2026: the shared settings named Bunta's manifest for all three bots, and the
        # Desk delivered Sasuke's and Shoukichi's approvals to Bunta. A bot with no manifest
        # of its own must not start, never fall back to another seat's.
        for bot, persona in PERSONA.items():
            box = Home()
            try:
                (box.home / f".config/dotcortex/claude-approval-{persona}.honey.local.json").unlink()
                result = box.run(bot, "--telegram")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"claude-approval-{persona}.honey.local.json", result.stderr)
                self.assertFalse(box.record.exists())
            finally:
                box.close()

    def test_shared_settings_name_no_approval_manifest(self):
        settings = json.loads((SHARE / "claude-settings.json").read_text())
        commands = [hook["command"] for group in settings["hooks"]["PermissionRequest"] for hook in group["hooks"]]
        self.assertEqual(commands, ["claude-hook-permission-request-kikin"])
        self.assertNotIn("SO_APPROVAL_KIKIN_MANIFEST", (SHARE / "claude-settings.json").read_text())

    def test_refuses_without_enabled_plugin(self):
        box = Home(plugin_enabled=False)
        try:
            result = box.run("opus", "--telegram")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not enabled", result.stderr)
            self.assertNotIn("dummy-test-value", result.stdout + result.stderr)
            self.assertFalse(box.record.exists())
        finally:
            box.close()

    def test_refuses_without_idle_hooks(self):
        # 2026-09-30: a bot that cannot tell claude-warm its turns ended never compacts.
        box = Home(idle_hooks=False)
        try:
            result = box.run("sonnet", "--telegram")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("claude-hook-idle-event", result.stderr)
            self.assertFalse(box.record.exists())
        finally:
            box.close()


class ServiceTests(AlarmLeakGuard):
    def test_one_body_for_the_three_services(self):
        self.assertEqual(sorted(p.name for p in OPENRC.iterdir()),
                         ["honey-bot", "honey-claude-install", "honey-claude-routing-watch"])

    def test_script_rules(self):
        text = (OPENRC / "honey-bot").read_text()
        self.assertTrue(text.startswith("#!/sbin/openrc-run\n"))
        self.assertNotRegex(text, r"\bneed\s+net\b")
        self.assertIn("use net dns", text)
        self.assertNotRegex(text, r"(^|[\s;'\"])PATH=['\"]?/", "PATH must only be appended to")
        self.assertIn('PATH=\\"\\${PATH}:', text)
        self.assertIn(': "${bot_user:=agent-claude}"', text)
        self.assertIn(': "${honey_claude_checkout:=/usr/local/share/dotcortex/DotCortex}"', text)
        self.assertIn('bot_launcher="${bot_lane}/bin/${RC_SVCNAME}"', text)
        self.assertIn("-perm /022", text, "must refuse a checkout the bot could edit")
        self.assertNotIn("${bot_home}/DotCortex", text, "never the bot's own checkout")
        self.assertNotIn("/home/gille", text)
        result = subprocess.run(["sh", "-n", str(OPENRC / "honey-bot")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_service_can_start_on_a_given_session(self):
        # /etc/conf.d/honey-<bot> resume=<session-id> reaches the launcher through
        # its --resume (2026-10-17); a malformed id is refused before anything starts.
        text = (OPENRC / "honey-bot").read_text()
        self.assertIn('resume="${resume:-}"', text)
        self.assertIn('[ -n "${resume}" ] && bot_args="${bot_args} --resume ${resume}"', text)
        # not exec'd by the pane: the pane records the exit status. The launcher still execs the supervisor under its own pid.
        self.assertIn("'${bot_launcher} ${bot_args}; rc=\\$?;", text)
        self.assertIn("resume must be a session id (UUID)", text)
        result = subprocess.run(["sh", "-n", str(OPENRC / "honey-bot")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_installer_dry_run_changes_nothing_and_refuses_a_user_checkout(self):
        result = subprocess.run([str(OPENRC / "honey-claude-install"), "--dry-run"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("a real run would refuse", result.stderr)
        for bot in BOTS:
            self.assertRegex(result.stdout, rf"(would: install -m 0755 -o root -g root \S+/openrc/honey-bot /etc/init.d/honey-{bot}|unchanged /etc/init.d/honey-{bot})")
        if os.getuid() != 0:
            real = subprocess.run([str(OPENRC / "honey-claude-install")], capture_output=True, text=True)
            self.assertNotEqual(real.returncode, 0)

    def test_workdirs_dry_run_plans_each_identity_file_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bot in BOTS:
                (root / bot).mkdir()
            (root / "opus/CLAUDE.md").write_text((SHARE / "CLAUDE.opus.md").read_text())
            (root / "sonnet/CLAUDE.md").write_text("stale\n")
            before = {p: p.read_text() for p in root.rglob("*") if p.is_file()}
            env = {**os.environ, "HONEY_CLAUDE_WORK_ROOT": tmp}
            result = subprocess.run([str(OPENRC / "honey-claude-install"), "--dry-run", "workdirs"],
                                    capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"unchanged {tmp}/opus/CLAUDE.md", result.stdout)
            for bot in ("sonnet", "haiku"):
                self.assertRegex(result.stdout, rf"would: install -m 0644 -o root -g \S+ \S+/CLAUDE\.{bot}\.md {re.escape(tmp)}/{bot}/CLAUDE\.md")
            self.assertRegex(result.stdout, rf"would: cp -p {re.escape(tmp)}/sonnet/CLAUDE\.md {re.escape(tmp)}/sonnet/CLAUDE\.md\.bak-")
            self.assertEqual(before, {p: p.read_text() for p in root.rglob("*") if p.is_file()})
            if os.getuid() != 0:
                real = subprocess.run([str(OPENRC / "honey-claude-install"), "workdirs"],
                                      capture_output=True, text=True, env=env)
                self.assertNotEqual(real.returncode, 0)

    # R-0190, R-0202 (2026-12-11): the Telegram plugin fork calls
    # ~/.local/share/dotcortex/telegram-attachments/custody.py in the bot user's home.
    # The lane carries the helper folder and `helpers` links it there from the system checkout.
    def helpers(self, home, *args):
        env = {**os.environ, "HONEY_CLAUDE_HELPER_HOME": str(home)}
        return subprocess.run([str(OPENRC / "honey-claude-install"), *args, "helpers"],
                              capture_output=True, text=True, env=env)

    def test_helpers_dry_run_plans_the_custody_link_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            result = self.helpers(home, "--dry-run")
            self.assertEqual(result.returncode, 0, result.stderr)
            dst = f"{tmp}/.local/share/dotcortex/telegram-attachments"
            self.assertRegex(result.stdout, rf"would: ln -s \S+/all/\.local/share/dotcortex/telegram-attachments {re.escape(dst)}")
            self.assertEqual(list(home.iterdir()), [])
            if os.getuid() != 0:
                self.assertNotEqual(self.helpers(home).returncode, 0)

    def test_helpers_leaves_a_correct_link_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / ".local/share/dotcortex"
            parent.mkdir(parents=True)
            (parent / "telegram-attachments").symlink_to(ROOT / "all/.local/share/dotcortex/telegram-attachments")
            result = self.helpers(Path(tmp), "--dry-run")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"unchanged {parent}/telegram-attachments", result.stdout)
            self.assertNotIn("would: ln", result.stdout)

    def test_helpers_never_replaces_a_real_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / ".local/share/dotcortex/telegram-attachments"
            target.mkdir(parents=True)
            (target / "custody.py").write_text("# someone's own copy\n")
            result = self.helpers(Path(tmp), "--dry-run")
            self.assertIn("not a link to the system checkout", result.stderr)
            self.assertNotIn("would: ln", result.stdout)
            self.assertEqual((target / "custody.py").read_text(), "# someone's own copy\n")


class LaneTests(AlarmLeakGuard):
    """The lane is a host service: never stowed, never on anyone's PATH."""

    def test_no_honey_overlay_launchers(self):
        self.assertFalse((ROOT / "honey/.local/bin").exists())
        self.assertFalse((ROOT / "honey/.local/share/honey-claude").exists())

    def test_lane_is_stow_ignored(self):
        self.assertIn("^/\\.local/share/dotcortex/honey-claude(/|$)",
                      (ROOT / "all/.stow-local-ignore").read_text().splitlines())

    @unittest.skipUnless(shutil.which("stow"), "GNU Stow is not installed")
    def test_no_active_stack_links_the_lane(self):
        layers = ROOT / "all/.local/bin/dotcortex-layers"
        for host in ("beelink", "x230", "t480s", "t480", "kikin-kushi"):
            pkgs = subprocess.run([str(layers), "resolve", "--host", host, "--user", "metsatron"],
                                  capture_output=True, text=True, check=True).stdout.split()
            with tempfile.TemporaryDirectory() as target:
                out = subprocess.run(["stow", "-n", "-v", f"--target={target}", "--ignore=\\.bak\\.", *pkgs],
                                     cwd=ROOT, capture_output=True, text=True)
            planned = out.stdout + out.stderr
            self.assertNotIn("All operations aborted", planned, host)
            links = {}  # replay the plan: stow reverts a fold with UNLINK when it must unfold
            for line in planned.splitlines():
                if m := re.match(r"UNLINK: (\S+)", line):
                    links.pop(m.group(1), None)
                elif m := re.match(r"LINK: (\S+) => (\S+)", line):
                    links[m.group(1)] = m.group(2)
            for rel, dest in links.items():
                self.assertNotIn("/dotcortex/honey-claude", dest, (host, rel))
                self.assertNotIn(rel, (".local", ".local/share", ".local/share/dotcortex"),
                                 (host, "a folded parent would expose the lane", dest))

    def test_context_block_is_shared_current_and_public_safe(self):
        texts = {bot: (SHARE / f"CLAUDE.{bot}.md").read_text() for bot in BOTS}
        # The reach-and-context block is shared; only the mail section is per-bot
        # (R-0094: each seat's own address and the whoami check).
        heads = {bot: text.split("# Reach and context", 1)[1].split("## Mail (MailCortex)", 1)[0]
                 for bot, text in texts.items()}
        self.assertEqual(len(set(heads.values())), 1, "the three bots share one context block")
        tails = {bot: text.split("## Sessions, transcripts and the corpus", 1)[1] for bot, text in texts.items()}
        self.assertEqual(len(set(tails.values())), 1, "the three bots share one context tail")
        mails = {bot: text.split("## Mail (MailCortex)", 1)[1].split("## Sessions, transcripts and the corpus", 1)[0]
                 for bot, text in texts.items()}
        self.assertEqual(len(set(mails.values())), 3, "each bot's mail section names its own seat")
        block = texts["opus"].split("# Reach and context", 1)[1]
        for needle in ("ssh kikin", "mailcortex inbox", "mailcortex read", "mailcortex send",
                       "mailcortex receipt", "handling_completed", "--in-reply-to", "[BRIEF]",
                       "Session Corpus Law", "doctrine-reference", "peer-agents", "meta-agents",
                       "helmstow --to honey", "session_id:", "rg -uu", "claude-code-md-pipeline"):
            self.assertIn(needle, block)
        for text in texts.values():
            self.assertNotIn("Opus 5.5", text, "Opus 5.5 left the menu on 2026-10-19")
            self.assertIsNone(re.search(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b", text), "a bot token shape")
            self.assertIsNone(re.search(r"(chat_id|user_id|api[_-]?key|password)\s*[:=]\s*\S", text, re.I))

    def test_boundary_law_names_the_vault_and_no_addresses(self):
        text = "".join((SHARE / f"CLAUDE.{bot}.md").read_text() for bot in BOTS)
        self.assertIn("Secret Vault", text)
        self.assertIsNone(re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text))


class SparseTests(AlarmLeakGuard):
    """The sparse system checkout carries everything the lane runs from DotCortex."""

    # all/.local/bin names that occur here only as English, or (mailcortex) as
    # claude-warm's injection-purpose label, never as a command it runs;
    # bunta-ops is Bunta's Kikin tool, only ever reached as `ssh kikin bunta-ops`
    PROSE_WORDS = {"agent", "launch", "mailcortex", "bunta-ops"}

    def patterns(self):
        return [l.strip() for l in (SHARE / "SPARSE").read_text().splitlines() if l.strip()]

    def covered(self, rel):
        for pat in self.patterns():
            pat = pat.lstrip("/")
            if rel == pat.rstrip("/") or (pat.endswith("/") and rel.startswith(pat)):
                return True
        return False

    def carried_files(self):
        files = [p for p in SHARE.rglob("*") if p.is_file()]
        for pat in self.patterns():
            path = ROOT / pat.strip("/")
            if path.is_file():
                files.append(path)
        return files

    def test_every_pattern_exists(self):
        for pat in self.patterns():
            self.assertTrue(pat.startswith("/"), pat)
            self.assertTrue((ROOT / pat.strip("/")).exists(), pat)
        self.assertIn("/all/.local/share/dotcortex/honey-claude/", self.patterns())

    def test_no_fleet_command_outside_the_sparse_set(self):
        fleet = {p.name for p in (ROOT / "all/.local/bin").iterdir()}
        for path in self.carried_files():
            tokens = set(re.findall(r"[A-Za-z0-9][A-Za-z0-9._+-]*", path.read_text(errors="replace")))
            for name in sorted((tokens & fleet) - self.PROSE_WORDS):
                self.assertTrue(self.covered(f"all/.local/bin/{name}"),
                                f"{path.relative_to(ROOT)} names all/.local/bin/{name}, which SPARSE does not carry")

    def test_no_repo_path_outside_the_sparse_set(self):
        for path in self.carried_files():
            for ref in re.findall(r"\ball/\.local/[A-Za-z0-9._/-]+", path.read_text(errors="replace")):
                ref = ref.rstrip("/.")
                if (ROOT / ref).is_dir():
                    ok = any(p.lstrip("/").startswith(ref + "/") for p in self.patterns()) or self.covered(ref + "/")
                else:
                    ok = self.covered(ref)
                self.assertTrue(ok, f"{path.relative_to(ROOT)} names {ref}, which SPARSE does not carry")

    def test_telegram_attachment_custody_helper_is_carried(self):
        # R-0190, R-0202: the plugin fork's attachment custody helper reaches Honey through the lane.
        for relative in ("all/.local/share/dotcortex/telegram-attachments/custody.py",
                         "all/.local/share/dotcortex/telegram-attachments/manifest.json"):
            self.assertTrue(self.covered(relative), relative)

    def test_shared_offline_compaction_runtime_and_retrieval_are_carried(self):
        for relative in ("all/.local/lib/dotcortex/offline_compact.py",
                         "all/.local/lib/dotcortex/compaction_settings.py",
                         "all/.local/lib/dotcortex/operator_alert.py",
                         "all/.local/bin/claude-compact-index"):
            self.assertTrue(self.covered(relative), relative)

    def test_launcher_fleet_bin_is_the_sparse_bin(self):
        text = (SHARE / "lib/launch.bash").read_text()
        rel = re.search(r'repo_bin="\$\(cd -- "\$LIB_DIR/([./]+bin)"', text).group(1)
        self.assertEqual((SHARE / "lib" / rel).resolve(), (ROOT / "all/.local/bin").resolve())

    def test_settings_hooks_resolve_inside_the_set(self):
        settings = json.loads((SHARE / "claude-settings.json").read_text())
        for groups in settings["hooks"].values():
            for group in groups:
                for hook in group["hooks"]:
                    name = hook["command"].split()[0]
                    self.assertTrue((BIN / name).is_file() or self.covered(f"all/.local/bin/{name}"), name)

    def test_settings_register_the_snapshot_writer_as_the_status_line(self):
        # 2026-11-13: no statusLine meant no status.json, so claude-warm's gate said busy to every wake after the first.
        settings = json.loads((SHARE / "claude-settings.json").read_text())
        self.assertEqual(settings["statusLine"], {"type": "command", "command": "claude-statusline"})
        self.assertTrue((ROOT / "all/.local/bin/claude-statusline").is_file())
        self.assertTrue(self.covered("all/.local/bin/claude-statusline"))

    @unittest.skipUnless(shutil.which("jq"), "SKIPPED: jq is not installed")
    def test_the_status_line_writes_the_snapshot_the_gate_reads_and_only_for_the_live_session(self):
        # Rehearsal of a seat: a runtime directory with the supervisor's state.json for this session, the status-line payload on stdin.
        channel, session = "claude-" + "ab" * 16, "11111111-2222-3333-4444-555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            chan = run / "claude-idle-compaction" / channel
            chan.mkdir(parents=True)
            (chan / "state.json").write_text(json.dumps({"session_id": session, "pid": os.getpid(), "pty_master_owned": True}))
            def feed(session_id, capacity=200000):
                payload = {"session_id": session_id, "cwd": tmp, "workspace": {"current_dir": tmp}, "model": {"display_name": "Claude Haiku 5.5"},
                           "context_window": {"total_input_tokens": 41234, "context_window_size": capacity, "used_percentage": 4.1}}
                env = {"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": str(run), "HOME": tmp}
                return subprocess.run(["bash", str(ROOT / "all/.local/bin/claude-statusline")], input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=30)
            result = feed("00000000-0000-0000-0000-000000000000")
            self.assertEqual(result.returncode, 0)
            self.assertFalse((chan / "status.json").exists(), "a snapshot was written for a session the supervisor does not own")
            result = feed(session)
            self.assertEqual(result.returncode, 0)
            snap = json.loads((chan / "status.json").read_text())
            self.assertEqual((snap["channel"], snap["session_id"], snap["current_input_context_tokens"]), (channel, session, 41234))
            self.assertEqual(snap["context_window_tokens"], 200000)
            for invalid in (None, True, "200000", 0, -1, 200000.5):
                self.assertEqual(feed(session,invalid).returncode,0)
                self.assertIsNone(json.loads((chan/"status.json").read_text())["context_window_tokens"])
            self.assertEqual(snap["model"], "Haiku 5.5")
            self.assertEqual(stat.S_IMODE((chan / "status.json").stat().st_mode), 0o600)

    def test_a_missing_status_line_is_a_warning_not_a_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = json.loads((SHARE / "claude-settings.json").read_text())
            del settings["statusLine"]
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps(settings))
            fake = Path(tmp) / "bin"
            fake.mkdir()
            (fake / "claude-hook-idle-event").write_text("#!/bin/sh\n")
            (fake / "claude-hook-idle-event").chmod(0o755)
            run = subprocess.run(["bash", "-c", f'source "{SHARE}/lib/launch.bash"; honey_claude_idle_hooks_preflight test "{path}"'],
                                 capture_output=True, text=True, env={"PATH": f"{fake}:/usr/bin:/bin"})
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("warning: no claude-statusline snapshot writer", run.stderr)

    def test_settings_carry_the_telegram_delivery_guard(self):
        # The bots are unstowed: --settings is their only hook source, so the guard must live here.
        settings = json.loads((SHARE / "claude-settings.json").read_text())
        stop = [h["command"] for g in settings["hooks"].get("Stop", []) for h in g["hooks"]]
        self.assertIn("claude-hook-telegram-delivery-guard", stop)

    def test_settings_register_the_idle_hook_wherever_the_fleet_does(self):
        # 2026-09-30: the lane shipped without it and no bot ever compacted.  The bots are
        # unstowed, so the fleet's ~/.claude/settings.json never reaches them: mirror it here.
        # The fleet's settings are a gitignored tangle output: read their org source block.
        org = (ROOT / "agents-hooks.org").read_text()
        block = re.search(r"#\+BEGIN_SRC json :tangle all/\.claude/settings\.shared\.json[^\n]*\n(.*?)\n#\+END_SRC",
                          org, re.S)
        fleet = json.loads(block.group(1))
        lane = json.loads((SHARE / "claude-settings.json").read_text())

        def idle_matchers(settings, event):
            return {g.get("matcher") for g in settings["hooks"].get(event, [])
                    if any(h["command"].split()[0] == "claude-hook-idle-event" for h in g["hooks"])}

        events = [e for e in fleet["hooks"] if idle_matchers(fleet, e)]
        self.assertTrue({"SessionStart", "Stop", "PostCompact"} <= set(events), events)
        for event in events:
            lane_matchers = idle_matchers(lane, event)
            if None in lane_matchers:
                continue  # an unmatched group sees every occurrence of the event
            self.assertTrue(idle_matchers(fleet, event) <= lane_matchers,
                            f"{event}: the lane does not register claude-hook-idle-event where the fleet does")

    def test_settings_turn_off_official_marketplace_auto_update(self):
        # R-0210: the bots run the Telegram plugin fork from the official marketplace's cache.
        settings = json.loads((SHARE / "claude-settings.json").read_text())
        self.assertIs(settings["extraKnownMarketplaces"]["claude-plugins-official"]["autoUpdate"], False)

    def test_settings_enable_the_telegram_plugin(self):
        # The preflight reads this file, not the agent account's ~/.claude/settings.json.
        settings = json.loads((SHARE / "claude-settings.json").read_text())
        self.assertIs(settings["enabledPlugins"]["telegram@claude-plugins-official"], True)
        self.assertEqual(settings["extraKnownMarketplaces"]["claude-plugins-official"]["source"],
                         {"source": "github", "repo": "anthropics/claude-plugins-official"})

    def test_sync_dry_run_is_sparse_blobless_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "DotCortex"
            out = subprocess.run([str(OPENRC / "honey-claude-install"), "--dry-run", "sync"], capture_output=True,
                                 text=True, env=dict(os.environ, HONEY_CLAUDE_CHECKOUT=str(dest)))
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("--filter=blob:none --no-checkout", out.stdout)
            self.assertIn("sparse-checkout init --no-cone", out.stdout)
            self.assertIn("config index.version 4", out.stdout)
            for pat in self.patterns():
                self.assertIn(pat, out.stdout)
            self.assertFalse(dest.exists())
            self.assertEqual(os.listdir(tmp), [])


FAKE_SUPERVISOR = '''#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time
home = os.environ["HOME"]
mode = open(os.path.join(home, "fake-mode")).read().strip()
json.dump({"argv": sys.argv[1:], "xdg": os.environ.get("XDG_RUNTIME_DIR")}, open(os.path.join(home, "fake-record.json"), "w"))
print("fake supervisor started", flush=True)
if mode == "die":
    print("fake supervisor: boom", file=sys.stderr, flush=True)
    sys.exit(3)
if mode == "slowdie":
    time.sleep(2)
    sys.exit(4)
fake = os.path.join(home, "fake-bin")
subprocess.Popen([os.path.join(fake, "claude")], start_new_session=True, pass_fds=(9,))
subprocess.Popen([os.path.join(fake, "bun"), "server.ts"], start_new_session=True)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # leaves its children behind, like a supervisor that was KILLed
signal.signal(signal.SIGHUP, lambda *_: sys.exit(0))
while True:
    time.sleep(0.2)
'''

STUBBORN = '''#!/usr/bin/env python3
import signal, time
for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
    signal.signal(number, signal.SIG_IGN)
time.sleep(120)
'''

HARNESS = r'''
set -u
ebegin() { printf 'BEGIN %s\n' "$*"; }
eend() { rc=$1; shift; [ "$rc" -eq 0 ] || printf 'FAILED %s\n' "$*"; return "$rc"; }
einfo() { printf 'INFO %s\n' "$*"; }
ewarn() { printf 'WARN %s\n' "$*"; }
eerror() { printf 'ERROR %s\n' "$*"; }
checkpath() { :; }
su() { shift 2; shift; sh -c "$1"; }
getent() { printf 'x:x:0:0:x:%s:/bin/sh\n' "$HOME"; }
# Never run a lifecycle function against the live tmux server.
[ "$(command -v tmux)" = "$HOME/fake-bin/tmux" ] || { echo "ABORT: tmux shim not in use"; exit 99; }
. "$SERVICE_SCRIPT"
# Refuse any script that would act on the real runtime, log or config paths (the live bots are the same account).
for path in "$xdg" "$bot_pidfile" "$bot_log"; do
    case "$path" in "$TEST_ROOT"/*) ;; *) echo "ABORT: $path is outside the test folder"; exit 99 ;; esac
done
"$@"
'''

SESSION = "11111111-2222-3333-4444-555555555555"


@unittest.skipUnless(shutil.which("tmux") and shutil.which("flock"), "needs tmux and flock")
class ServiceLifecycleTests(AlarmLeakGuard):
    """start() and stop() run for real, on a private tmux socket, with a stand-in supervisor and stand-in transcript."""

    def setUp(self):
        super().setUp()
        self.box = Home()
        self.addCleanup(self.box.tmp.cleanup)
        home = self.box.home
        self.fake = home / "fake-bin"
        self.fake.mkdir()
        self.run_root = Path(self.box.tmp.name) / "runroot"
        self.xdg = self.run_root / "honey-haiku"
        self.xdg.mkdir(parents=True)
        self.logs = Path(self.box.tmp.name) / "log"
        self.logs.mkdir()
        self.confd = Path(self.box.tmp.name) / "conf.d"
        self.confd.mkdir()
        self.state = home / ".claude/channels/telegram-haiku"
        self.sock = Path(self.box.tmp.name) / "t.sock"
        real_tmux = shutil.which("tmux")
        Home.script(self.fake / "tmux", f'unset TMUX\nexec {real_tmux} -f /dev/null -S {self.sock} "$@"\n')
        for name, body in (("mailcortex-claude-warm", FAKE_SUPERVISOR), ("claude", STUBBORN), ("bun", STUBBORN)):
            path = self.fake / name
            path.write_text(body)
            path.chmod(0o755)
        self.mode("ok")
        self.addCleanup(self.reap)

    def mode(self, value):
        (self.box.home / "fake-mode").write_text(value)

    def seat_processes(self, state=None):
        needle = f"TELEGRAM_STATE_DIR={state or self.state}".encode()
        found = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            try:
                if needle in (proc / "environ").read_bytes().split(b"\0") and (proc / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                    found.append(int(proc.name))
            except OSError:
                continue
        return found

    def reap(self):
        for pid in self.seat_processes() + self.seat_processes(str(self.state) + "-other"):
            try:
                os.kill(pid, 9)
            except OSError:
                pass

    def service(self, function, **conf):
        env = {"HOME": str(self.box.home), "PATH": f"{self.fake}:{self.box.bin}:/usr/bin:/bin",
               "RC_SVCNAME": "honey-haiku", "SERVICE_SCRIPT": str(OPENRC / "honey-bot"),
               "bot_user": subprocess.check_output(["id", "-un"], text=True).strip(),
               "TEST_ROOT": self.box.tmp.name, "honey_claude_checkout": str(ROOT), "honey_run_root": str(self.run_root), "HONEY_RUN_ROOT": str(self.run_root),
               "honey_log_dir": str(self.logs), "honey_confd": str(self.confd),
               "honey_up_wait": "8", "honey_up_hold": "3", "honey_stop_wait": "3"}
        env.update(conf)
        return subprocess.run(["sh", "-c", HARNESS, "harness", function], env=env, capture_output=True, text=True, timeout=90)

    def log(self):
        path = self.logs / "honey-haiku.log"
        return path.read_text(errors="replace") if path.exists() else ""

    def record(self):
        return json.loads((self.box.home / "fake-record.json").read_text())

    def transcript(self):
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(self.box.home / "honey-work/haiku"))
        folder = self.box.home / ".claude/projects" / slug
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{SESSION}.jsonl").write_text('{"stand-in": true}\n')

    def test_start_reports_ok_only_for_a_seat_that_is_up_and_logs_from_the_first_byte(self):
        result = self.service("start")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.service("status").returncode, 0)
        self.assertIn("fake supervisor started", self.log())

    def test_a_supervisor_that_dies_at_once_fails_the_start_and_leaves_its_words_in_the_log(self):
        self.mode("die")
        result = self.service("start")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("did not stay up", result.stdout)
        self.assertIn("boom", self.log())
        self.assertIn("launcher exited 3", self.log())

    def test_a_supervisor_that_dies_seconds_later_fails_the_start_too(self):
        self.mode("slowdie")
        result = self.service("start")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("launcher exited 4", self.log())

    def test_a_launcher_refusal_is_in_the_log(self):
        (self.box.home / ".config/dotcortex/claude-approval-shoukichi.honey.local.json").unlink()
        result = self.service("start")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("approval manifest) is missing", self.log())

    def test_stop_ends_the_whole_seat_and_the_next_start_is_not_refused(self):
        self.assertEqual(self.service("start").returncode, 0)
        time.sleep(0.5)
        self.assertGreaterEqual(len(self.seat_processes()), 3)
        result = self.service("stop")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.seat_processes(), [])
        again = self.service("start")
        self.assertEqual(again.returncode, 0, again.stdout + self.log())

    def test_stop_leaves_another_seat_alone(self):
        other = subprocess.Popen([str(self.fake / "claude")], env={"PATH": "/usr/bin:/bin", "TELEGRAM_STATE_DIR": str(self.state) + "-other"})
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        self.assertEqual(self.service("start").returncode, 0)
        self.assertEqual(self.service("stop").returncode, 0)
        self.assertIsNone(other.poll())

    def test_start_refuses_while_a_seat_process_is_still_running(self):
        self.assertEqual(self.service("start").returncode, 0)
        result = self.service("start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("still running", result.stdout)
        self.assertEqual(self.service("status").returncode, 0)

    def test_resume_from_conf_reaches_the_supervisor(self):
        self.transcript()
        result = self.service("start", resume=SESSION)
        self.assertEqual(result.returncode, 0, result.stdout + self.log())
        argv = self.record()["argv"]
        self.assertEqual(argv[argv.index("--resume") + 1], SESSION)
        self.assertIn("every start", result.stdout)

    def test_resume_once_is_used_exactly_once(self):
        self.transcript()
        once = self.confd / "honey-haiku.resume-once"
        once.write_text(SESSION + "\n")
        self.assertEqual(self.service("start").returncode, 0)
        self.assertIn("--resume", self.record()["argv"])
        self.assertFalse(once.exists())
        self.assertEqual(self.service("stop").returncode, 0)
        self.assertEqual(self.service("start").returncode, 0)
        self.assertNotIn("--resume", self.record()["argv"])

    def test_resume_of_a_session_with_no_transcript_is_refused_before_anything_starts(self):
        result = self.service("start", resume=SESSION)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no transcript", result.stdout)
        self.assertEqual(self.seat_processes(), [])

    def test_a_malformed_resume_once_is_refused(self):
        (self.confd / "honey-haiku.resume-once").write_text("latest\n")
        result = self.service("start")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("session id", result.stdout)
        self.assertEqual(self.seat_processes(), [])

    def test_the_pane_does_not_outlive_the_launcher(self):
        # nurse-joy types /exit, then asks whether the session still exists: a pane that lingers would answer yes and vanish.
        self.assertNotIn("sleep", (OPENRC / "honey-bot").read_text().split("tmux new-session", 1)[1].split("pipe-pane -o", 1)[0])

    def test_stop_never_kills_by_group_or_server(self):
        text = (OPENRC / "honey-bot").read_text()
        for banned in ("kill-server", "cgroup", "pkill", "killall"):
            self.assertNotIn(banned, "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#")))


class RuntimeDirectoryTests(AlarmLeakGuard):
    def setUp(self):
        super().setUp()
        self.box = Home()
        self.addCleanup(self.box.tmp.cleanup)
        self.run_root = Path(self.box.tmp.name) / "runroot"
        (self.run_root / "honey-haiku").mkdir(parents=True)
        (self.run_root / "honey-opus").mkdir()

    def launch(self, xdg):
        result = self.box.run("haiku", "--telegram", extra_env={"HONEY_RUN_ROOT": str(self.run_root), "XDG_RUNTIME_DIR": xdg})
        return result

    def test_a_missing_runtime_directory_falls_back_to_the_seats_own(self):
        result = self.launch("/nonexistent/run/user/2002")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.run_root / "honey-haiku/honey-haiku.pid").exists())

    def test_another_seats_runtime_directory_is_not_used(self):
        result = self.launch(str(self.run_root / "honey-opus"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.run_root / "honey-haiku/honey-haiku.pid").exists())
        self.assertFalse((self.run_root / "honey-opus/honey-haiku.pid").exists())

    def test_no_usable_runtime_directory_says_so_and_never_blames_another_session(self):
        (self.run_root / "honey-haiku").rmdir()
        result = self.launch("/proc/nowhere")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("runtime directory", result.stderr)
        self.assertNotIn("another session owns", result.stderr)


if __name__ == "__main__":
    unittest.main()
