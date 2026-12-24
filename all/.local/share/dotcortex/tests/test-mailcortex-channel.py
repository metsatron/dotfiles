#!/usr/bin/env python3
"""End-to-end fixture for mailcortex-channel against the real mailcortex CLI."""

import shutil
import json
import hashlib
import hmac
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

CHANNEL = os.environ.get("MAILCORTEX_CHANNEL", str(Path("~/.local/bin/mailcortex-channel").expanduser()))
AGENT, FACE, STRANGER = "fable@test.helm", "seat+xmpp-bridge@test.helm", "stranger@test.helm"
ROOT = Path(__file__).resolve().parents[5]
AURYN_ARTIFACT = ROOT / "all/.config/dotcortex/mailcortex-channel-auryn.json"
# The supervisor's own development-channel entry pattern (agents-claude-idle-supervisor.org):
DEVELOPMENT_CHANNEL_ENTRY_RE = re.compile(
    r"^(?:server:[A-Za-z0-9_.:-]{1,160}|plugin:[A-Za-z0-9_.:-]{1,96}@[A-Za-z0-9_.:-]{1,96})$"
)
FLEET_SEAT_ADDRESSES = {
    "auryn@kikin.helm", "aura@honey.helm", "bunta@kikin.helm", "claudeificus@kikin.helm",
    "ecco@kikin.helm", "fable@kikin.helm", "gemma@kikin.helm", "haiku@kikin.helm",
    "helmastra@kikin.helm", "helmductor@kikin.helm", "hermes@kikin.helm",
    "honey-badger@honey.helm", "honey-codex@honey.helm", "nano@kikin.helm",
    "orcinus-orca@kikin.helm", "sasuke@kikin.helm", "shoukichi@kikin.helm",
}


class ChannelTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.env = dict(os.environ, MAILCORTEX_ROOT=str(tmp / "Mail"), MAILCORTEX_RUNTIME=str(tmp / "state"))
        (tmp / "Mail").mkdir()
        self.mc(["provision", AGENT, FACE, STRANGER])
        self.proc = subprocess.Popen(
            [CHANNEL, "--address", AGENT, "--allow-from", FACE, "--poll", "0.2"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env)
        self.tmp = tmp

    def tearDown(self):
        self.proc.kill()
        self.proc.wait()

    def mc(self, args):
        return subprocess.run(["mailcortex", *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def send(self, payload):
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def recv(self):
        return json.loads(self.proc.stdout.readline())

    def test_round_trip(self):
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        init = self.recv()
        self.assertIn("claude/channel", init["result"]["capabilities"]["experimental"])
        self.assertNotIn("claude/channel/permission", init["result"]["capabilities"]["experimental"])
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"] for t in self.recv()["result"]["tools"]}
        self.assertEqual(tools, {"reply", "receipt"})

        self.mc(["send", "--from", STRANGER, "--to", AGENT, "--subject", "nope", "--body", "ignore me"])
        self.mc(["send", "--from", FACE, "--to", AGENT, "--subject", "[xmpp] hi", "--body", "hello agent"])
        note = self.recv()
        self.assertEqual(note["method"], "notifications/claude/channel")
        self.assertEqual(note["params"]["content"], "hello agent")
        self.assertEqual(note["params"]["meta"]["from"], FACE)
        mid = note["params"]["meta"]["message_id"]

        states = [line.split("\t")[0] + ":" + line.split("\t")[3] for line in self.mc(["inbox", AGENT]).splitlines()]
        self.assertIn("new:" + STRANGER, states)
        self.assertIn("cur:" + FACE, states)

        self.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                   "params": {"name": "reply", "arguments": {"to": FACE, "text": "hello human", "in_reply_to": mid}}})
        result = self.recv()["result"]
        self.assertFalse(result["isError"], result)
        rows = self.mc(["inbox", FACE]).splitlines()
        self.assertEqual(len(rows), 1)
        self.assertIn(AGENT, rows[0])
        reply_name = rows[0].split("\t")[1]
        reply_rendered = self.mc(["read", FACE, reply_name])
        self.assertIn("In-Reply-To: " + mid, reply_rendered)
        self.assertIn("References: " + mid, reply_rendered)
        receipts = list((self.tmp / "state" / "receipts" / "fable").glob("*.json"))
        self.assertEqual(len(receipts), 1)
        self.assertIn("handling_completed", receipts[0].read_text())

        self.send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                   "params": {"name": "reply", "arguments": {"to": "not an address", "text": "x"}}})
        self.assertTrue(self.recv()["result"]["isError"])


class PermissionChannelTest(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.tmp = tmp
        self.env = dict(os.environ, MAILCORTEX_ROOT=str(tmp / "Mail"), MAILCORTEX_RUNTIME=str(tmp / "state"))
        (tmp / "Mail").mkdir()
        self.mc(["provision", AGENT, FACE, STRANGER])
        self.secret = tmp / "permission.secret"
        self.secret.write_text("s" * 32)
        self.secret.chmod(0o600)
        self.proc = subprocess.Popen(
            [CHANNEL, "--address", AGENT, "--allow-from", FACE,
             "--permission-secret", str(self.secret), "--bridge-address", FACE,
             "--poll", "0.2"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=self.env)
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18"}})
        init = self.recv()
        self.assertIn("claude/channel/permission", init["result"]["capabilities"]["experimental"])
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tearDown(self):
        self.proc.kill()
        self.proc.wait()

    def mc(self, args):
        return subprocess.run(["mailcortex", *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def send(self, payload):
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()

    def recv(self):
        return json.loads(self.proc.stdout.readline())

    def auth(self, seat, request_id, behavior, timestamp):
        stamp = str(timestamp)
        material = f"{seat} | {request_id} | {behavior} | {stamp}".encode()
        digest = hmac.new(b"s" * 32, material, hashlib.sha256).hexdigest()
        return (f"seat={seat};request_id={request_id};behavior={behavior};"
                f"timestamp={stamp};hmac={digest}")

    def deliver(self, body="Permission decision", auth=None):
        args = ["send", "--from", FACE, "--to", AGENT,
                "--subject", "permission", "--body", body]
        if auth is not None:
            args.extend(["--permission-auth", auth])
        self.mc(args)

    def ordinary(self):
        note = self.recv()
        self.assertEqual(note["method"], "notifications/claude/channel")
        return note

    def test_permission_request_shape_and_forged_decisions(self):
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel/permission_request",
                   "params": {"request_id": "abcde", "tool_name": "Bash",
                               "description": "run a command", "input_preview": "echo fixture"}})
        for _ in range(50):
            rows = self.mc(["inbox", FACE]).splitlines()
            if rows:
                break
            time.sleep(0.02)
        self.assertEqual(len(rows), 1)
        request = self.mc(["read", FACE, rows[0].split("\t")[1]])
        self.assertIn("Subject: [permission] Bash", request)
        self.assertIn("request_id: abcde", request)
        self.assertIn("yes abcde / no abcde", request)

        self.deliver(auth=None)
        self.ordinary()
        self.deliver(auth=self.auth("fable", "abcde", "allow", int(time.time() - 601)))
        self.ordinary()
        valid_auth = self.auth("fable", "abcde", "allow", int(time.time()))
        forged = valid_auth[:-1] + ("0" if valid_auth[-1] != "0" else "1")
        self.deliver(auth=forged)
        self.ordinary()
        self.deliver(auth=self.auth("fable", "bcdef", "allow", int(time.time())))
        self.ordinary()
        self.deliver(auth=self.auth("worker", "abcde", "allow", int(time.time())))
        self.ordinary()

        self.deliver(body="yes abcde", auth=self.auth("fable", "abcde", "allow", int(time.time())))
        decision = self.recv()
        self.assertEqual(decision["method"], "notifications/claude/channel/permission")
        self.assertEqual(decision["params"], {"request_id": "abcde", "behavior": "allow"})
        self.deliver(body="yes abcde", auth=self.auth("fable", "abcde", "allow", int(time.time())))
        self.ordinary()


class AurynActivationArtifactTest(unittest.TestCase):
    """The auryn@kikin.helm channel-trial artifact, validated from the repo only.

    No live binary, no mailbox, no route: this suite reads the tangled review
    artifact and checks the exact launch-config change the coordinator applies
    in ~/HelmCortex/FORGE/bin/claude-auryn, plus the prepared (not applied)
    seat-registry delta. Pure file assertions, so it passes on any machine.
    """

    def setUp(self):
        self.assertTrue(AURYN_ARTIFACT.is_file(),
                        "all/.config/dotcortex/mailcortex-channel-auryn.json is not tangled")
        self.artifact = json.loads(AURYN_ARTIFACT.read_text(encoding="utf-8"))

    def test_schema_seat_and_unapplied(self):
        self.assertEqual(self.artifact["schema"], "dotcortex.mailcortex-channel-activation.v1")
        self.assertEqual(self.artifact["seat"], "auryn")
        self.assertEqual(self.artifact["address"], "auryn@kikin.helm")
        self.assertIs(self.artifact["applied"], False, "a review artifact is never applied by tangle")

    def test_mcp_server_is_registered_for_her_address_only(self):
        server = self.artifact["launch"]["mcp_server"]
        self.assertEqual(self.artifact["launch"]["mcp_server_name"], "mailcortex")
        self.assertEqual(server["command"], "mailcortex-channel")
        args = server["args"]
        self.assertEqual(args[args.index("--address") + 1], "auryn@kikin.helm")
        allow = [args[i + 1] for i, value in enumerate(args) if value == "--allow-from"]
        self.assertEqual(sorted(allow), sorted(self.artifact["allow_from"]))
        self.assertNotIn("--permission-secret", args, "permission relay stays off")
        self.assertNotIn("--bridge-address", args, "permission relay stays off")
        self.assertEqual(self.artifact["launch"]["permission_relay"], "off")

    def test_allow_from_covers_the_fleet_seat_addresses_that_mail_her(self):
        self.assertTrue(FLEET_SEAT_ADDRESSES.issubset(set(self.artifact["allow_from"])),
                        f"missing: {sorted(FLEET_SEAT_ADDRESSES - set(self.artifact['allow_from']))}")

    def test_channels_add_server_mailcortex_and_keep_telegram(self):
        launch = self.artifact["launch"]
        self.assertEqual(launch["channels_before"], ["plugin:telegram@claude-plugins-official"])
        self.assertEqual(launch["channels_after"],
                         ["plugin:telegram@claude-plugins-official", "server:mailcortex"])
        self.assertEqual(launch["warm"], "mailcortex-claude-warm")

    def test_dev_channel_opt_in_matches_the_supervisors_entry_pattern(self):
        env = self.artifact["launch"]["env"]
        self.assertEqual(env, {"CLAUDE_WARM_ACCEPT_DEV_CHANNELS": "server:mailcortex"})
        self.assertIsNotNone(DEVELOPMENT_CHANNEL_ENTRY_RE.fullmatch(env["CLAUDE_WARM_ACCEPT_DEV_CHANNELS"]),
                             "accepted_development_channels() validates entries with this pattern")

    def test_registry_delta_parks_auryn_without_touching_other_fields(self):
        delta = self.artifact["registry_delta"]
        self.assertEqual(delta["file"], "~/.config/mailcortex/seats.json")
        self.assertEqual(delta["host"], "kikin-kushi")
        self.assertEqual(delta["seat"], "auryn")
        self.assertIn("\"parked\": true", delta["change"])
        self.assertIn("mailcortex-channel", delta["parked_reason"])
        self.assertIn("revalidates the registry between scans", delta["change"])


if __name__ == "__main__":
    unittest.main()
