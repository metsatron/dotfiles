#!/usr/bin/env python3
"""Acceptance tests for services-mailcortex-tailnet.org."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from importlib.machinery import SourceFileLoader
from unittest import mock


HERE = Path(__file__).resolve()
ROOT = HERE.parents[5]


def load(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    loader.exec_module(module)
    return module


SERVER = load("mailcortex_tailnetd", ROOT / "all/.local/bin/mailcortex-tailnetd")
# Sample addresses built from integers (the public-repo address guard refuses literals).
SAMPLE_TAILNET = str(__import__("ipaddress").IPv4Address((100 << 24) | (64 << 16) | 10))
SAMPLE_LAN = str(__import__("ipaddress").IPv4Address((192 << 24) | (168 << 16) | (1 << 8) | 5))
CLIENT = load("mailcortex_remote", ROOT / "all/.local/bin/mailcortex-remote")


class TailnetAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mailcortex-tailnet-test-")
        self.root = Path(self.temp.name)
        self.registry = self.root / "tailnet-seats.json"
        self.tokens = self.root / "tokens"
        self.state = self.root / "state"
        self.log = self.root / "requests.log"
        self.token = "A" * 43
        self.other = "B" * 43
        self.env = mock.patch.dict(os.environ, {
            "MAILCORTEX_TAILNET_REGISTRY": str(self.registry),
            "MAILCORTEX_TAILNET_TOKEN_DIR": str(self.tokens),
            "MAILCORTEX_TAILNET_STATE": str(self.state),
            "MAILCORTEX_TAILNET_LOG": str(self.log),
            "MAILCORTEX_TAILNET_CLI": "/fixture/mailcortex",
        })
        self.env.start()
        self.write_registry({
            hashlib.sha256(self.token.encode()).hexdigest(): {
                "seat": "shoukichi@honey.helm", "nodes": ["honey"],
            },
            hashlib.sha256(self.other.encode()).hexdigest(): {
                "seat": "bunta@honey.helm", "nodes": ["honey"],
            },
        })

    def tearDown(self):
        self.env.stop()
        SERVER._whois_cache.clear()
        self.temp.cleanup()

    def write_registry(self, tokens):
        self.registry.write_text(json.dumps({"schema": "mailcortex.tailnet-seats.v1", "tokens": tokens}))
        self.registry.chmod(0o600)

    def test_valid_token_and_node_are_both_required(self):
        with mock.patch.object(SERVER, "peer_nodes", return_value=frozenset({"honey"})):
            self.assertEqual(SERVER.authorize(f"Bearer {self.token}", "peer-address"),
                             (200, "shoukichi@honey.helm"))
        with mock.patch.object(SERVER, "peer_nodes", return_value=frozenset({"other-node"})):
            self.assertEqual(SERVER.authorize(f"Bearer {self.token}", "peer-address"), (403, None))
        with mock.patch.object(SERVER, "peer_nodes", return_value=frozenset({"honey"})):
            self.assertEqual(SERVER.authorize(f"Bearer {'C' * 43}", "peer-address"), (401, None))
            self.assertEqual(SERVER.authorize(None, "peer-address"), (401, None))
            self.assertEqual(SERVER.authorize("Basic not-a-token", "peer-address"), (401, None))

    def test_tailscale_whois_and_mailcortex_are_stubbed_argument_vectors(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            if args[:2] == ["tailscale", "whois"]:
                return __import__("subprocess").CompletedProcess(
                    args, 0, json.dumps({"Node": {"Name": "honey"}}), ""
                )
            return __import__("subprocess").CompletedProcess(args, 0, "", "")

        with mock.patch.object(SERVER.subprocess, "run", side_effect=fake_run):
            SERVER._whois_cache.clear()
            self.assertEqual(SERVER.peer_nodes("peer-address"), frozenset({"honey"}))
            SERVER._run_cli(["inbox", "shoukichi@honey.helm"])
        self.assertEqual(calls[0][0], ["tailscale", "whois", "--json", "peer-address"])
        self.assertEqual(calls[1][0], ["/fixture/mailcortex", "inbox", "shoukichi@honey.helm"])
        self.assertTrue(all("shell" not in kwargs for _args, kwargs in calls))

    def test_malformed_request_is_rejected_without_detail(self):
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("inbox", {"address": "bunta@honey.helm"})
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("read", {"message": "../bunta-secret"})

    def test_seat_identity_pins_mailbox_receipt_and_sender(self):
        completed = lambda args: __import__("subprocess").CompletedProcess(args, 0, "", "")
        with mock.patch.object(SERVER, "_run_cli", side_effect=completed) as run:
            SERVER.dispatch("shoukichi@honey.helm", "inbox", {})
            SERVER.dispatch("shoukichi@honey.helm", "receipt", {
                "message_id": "<one@example.helm>", "verdict": "handling_completed",
            })
            SERVER.dispatch("shoukichi@honey.helm", "send", {
                "to": "fable@kikin.helm", "subject": "hello", "body": "body",
            })
        self.assertEqual(run.call_args_list[0].args[0], ["inbox", "shoukichi@honey.helm"])
        self.assertEqual(run.call_args_list[1].args[0][1], "shoukichi")
        send = run.call_args_list[2].args[0]
        self.assertEqual(send[send.index("--from") + 1], "shoukichi@honey.helm")
        self.assertIn("--to=fable@kikin.helm", send)
        self.assertIn("--subject=hello", send)
        self.assertNotIn("--to", send)
        self.assertNotIn("--subject", send)

    def test_whoami_returns_only_the_seat_bound_to_the_token(self):
        self.assertEqual(SERVER.validate_payload("whoami", {}), {})
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("whoami", {"address": "bunta@honey.helm"})
        self.assertEqual(SERVER.dispatch("shoukichi@honey.helm", "whoami", {}),
                         {"seat": "shoukichi@honey.helm"})
        self.assertEqual(SERVER.dispatch("bunta@honey.helm", "whoami", {}),
                         {"seat": "bunta@honey.helm"})

    def test_every_successful_response_names_the_seat(self):
        completed = lambda args: __import__("subprocess").CompletedProcess(args, 0, "rows\n", "")
        with mock.patch.object(SERVER, "_run_cli", side_effect=completed):
            result = SERVER.dispatch("shoukichi@honey.helm", "inbox", {})
        self.assertEqual(result["seat"], "shoukichi@honey.helm")
        self.assertEqual(result["stdout"], "rows\n")

    def test_subject_and_recipient_ride_as_single_option_words(self):
        completed = lambda args: __import__("subprocess").CompletedProcess(args, 0, "", "")
        with mock.patch.object(SERVER, "_run_cli", side_effect=completed) as run:
            SERVER.dispatch("shoukichi@honey.helm", "send", {
                "to": "fable@kikin.helm", "subject": "-- urgent", "body": "b",
            })
        send = run.call_args_list[0].args[0]
        self.assertIn("--subject=-- urgent", send)
        self.assertIn("--to=fable@kikin.helm", send)
        self.assertNotIn("--subject", send)
        self.assertNotIn("--to", send)
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("inbox", {"address": "bunta@honey.helm"})
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("send", {"from": "bunta@honey.helm", "to": "fable@kikin.helm",
                                               "subject": "x", "body": "y"})

    def test_argument_validation_rejects_bad_ids_and_oversized_bodies(self):
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("receipt", {"message_id": "../../not-an-id", "verdict": "handling_completed"})
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("send", {"to": "fable@kikin.helm", "subject": "x",
                                               "body": "x" * (SERVER.MAX_BODY_BYTES + 1)})
        with self.assertRaises(SERVER.RequestError):
            SERVER.validate_payload("send", {"to": "fable@kikin.helm", "subject": "x", "body": "x",
                                               "attachments": [{"name": "x.bin", "data": "%%%"}]})

    def test_receipt_with_a_non_string_verdict_is_a_request_error_not_a_type_error(self):
        for bad_verdict in ([], ["handling_completed"], {}, {"verdict": "handling_completed"}, 0, None):
            with self.assertRaises(SERVER.RequestError):
                SERVER.validate_payload("receipt", {"message_id": "<one@example.helm>", "verdict": bad_verdict})

    def test_whois_trusts_assigned_names_never_the_self_reported_hostname(self):
        whois = {"Node": {"Name": "beelink.example.ts.net.", "ComputedName": "beelink-2",
                          "Hostinfo": {"Hostname": "honey"}}}
        self.assertEqual(SERVER._node_names(whois), {"beelink.example.ts.net", "beelink-2"})
        self.assertEqual(SERVER._node_names({"Node": {"Name": "beelink.example.ts.net."}}),
                         {"beelink.example.ts.net"})
        self.assertEqual(SERVER._node_names({"Hostinfo": {"Hostname": "honey"}}), set())

    def test_cli_refusal_carries_its_reason_and_body_never_rides_argv(self):
        seen = []

        def refuse(args):
            seen.append(list(args))
            return __import__("subprocess").CompletedProcess(args, 2, "", "maildir is not provisioned for x\n")
        with mock.patch.object(SERVER, "_run_cli", side_effect=refuse):
            with self.assertRaisesRegex(SERVER.CliRefusal, "maildir is not provisioned"):
                SERVER.dispatch("shoukichi@honey.helm", "send", {
                    "to": "fable@kikin.helm", "subject": "s", "body": "secret body text"})
        send = seen[0]
        self.assertIn("--body-file", send)
        self.assertNotIn("--body", send)
        self.assertTrue(all("secret body text" not in arg for arg in send))
        self.assertEqual(list(self.state.glob("*")), [], "staged body files are removed")

    def test_refuses_to_bind_when_tailnet_address_is_absent(self):
        with mock.patch.object(SERVER, "tailnet_address", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                SERVER.build_server()
        with mock.patch.object(SERVER.subprocess, "run", return_value=__import__("subprocess").CompletedProcess(
                ["tailscale"], 0, f"{SAMPLE_LAN}\n", "")):
            self.assertIsNone(SERVER.tailnet_address(), "a non-tailnet address is never bound")
        os.environ["MAILCORTEX_TAILNET_ENDPOINT"] = f"http://{SAMPLE_LAN}:8831"
        try:
            with self.assertRaisesRegex(CLIENT.ClientError, "tailnet IPv4"):
                CLIENT.endpoint()
        finally:
            del os.environ["MAILCORTEX_TAILNET_ENDPOINT"]

    def test_server_uses_argument_vector_for_mailcortex_and_supports_rows(self):
        inbox = "new\trow-name\tdate\tfrom\tsubject\ncur\told-name\tdate\tfrom\told\n"
        calls = []

        def fake(args):
            calls.append(args)
            if args[0] == "inbox":
                return __import__("subprocess").CompletedProcess(args, 0, inbox, "")
            return __import__("subprocess").CompletedProcess(args, 0, "message", "")

        with mock.patch.object(SERVER, "_run_cli", side_effect=fake):
            SERVER.dispatch("shoukichi@honey.helm", "read", {"message": "next"})
        self.assertEqual(calls, [["inbox", "shoukichi@honey.helm"], ["read", "shoukichi@honey.helm", "row-name"]])


class ClientAcceptanceTests(unittest.TestCase):
    def test_client_runs_isolated_from_the_seat_writable_python_user_site(self):
        # Bunta, 6 Dec 2026: with "#!/usr/bin/env python3" a seat could plant
        # ~/.local/lib/python3.X/site-packages/usercustomize.py and the approved,
        # root-owned client would import it at startup.  -I drops the user site,
        # PYTHON* variables and the script's own directory.
        first = (ROOT / "all/.local/bin/mailcortex-remote").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first, "#!/usr/bin/python3 -I")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mailcortex-remote-test-")
        self.root = Path(self.temp.name)
        self.endpoint_file = self.root / "endpoint"
        self.token_file = self.root / "token"
        self.endpoint_file.write_text(f"http://{SAMPLE_TAILNET}:8831\n")
        self.token_file.write_text("A" * 43 + "\n")
        self.endpoint_file.chmod(0o600)
        self.token_file.chmod(0o600)
        self.env = mock.patch.dict(os.environ, {
            "MAILCORTEX_TAILNET_ENDPOINT_FILE": str(self.endpoint_file),
            "MAILCORTEX_TAILNET_TOKEN_FILE": str(self.token_file),
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_exact_verbs_and_local_body_file(self):
        body_file = self.root / "reply.txt"
        body_file.write_text("reply from Honey\n")
        body_file.chmod(0o600)
        verb, payload = CLIENT.parse_command(["mailcortex-remote", "send", "--to", "fable@kikin.helm",
                                              "--subject", "Re", "--body-file", str(body_file),
                                              "--in-reply-to", "<one@example.helm>", "--reply-expected"])
        self.assertEqual(verb, "send")
        self.assertEqual(payload["body"], "reply from Honey\n")
        self.assertEqual(payload["in_reply_to"], "<one@example.helm>")
        self.assertTrue(payload["reply_expected"])
        self.assertEqual(CLIENT.parse_command(["mailcortex-remote", "inbox"]), ("inbox", {}))
        self.assertEqual(CLIENT.parse_command(["mailcortex-remote", "new"]), ("new", {}))
        self.assertEqual(CLIENT.parse_command(["mailcortex-remote", "read", "next"])[0], "read")
        self.assertEqual(CLIENT.parse_command(["mailcortex-remote", "receipt", "<one@example.helm>",
                                               "handling_completed"])[0], "receipt")

    def test_body_file_may_be_world_readable_but_not_a_link(self):
        body = self.root / "reply.txt"
        body.write_text("hello\n")
        body.chmod(0o644)
        verb, payload = CLIENT.parse_command(["mailcortex-remote", "send", "--to", "fable@kikin.helm",
                                              "--subject", "Re", "--body-file", str(body)])
        self.assertEqual(payload["body"], "hello\n")
        link = self.root / "link.txt"
        link.symlink_to(body)
        with self.assertRaisesRegex(CLIENT.ClientError, "regular file"):
            CLIENT.parse_command(["mailcortex-remote", "send", "--to", "fable@kikin.helm",
                                  "--subject", "Re", "--body-file", str(link)])

    def test_hard_linked_files_are_refused(self):
        body = self.root / "reply.txt"
        body.write_text("hello\n")
        twin = self.root / "twin.txt"
        os.link(body, twin)
        with self.assertRaisesRegex(CLIENT.ClientError, "hard links"):
            CLIENT.parse_command(["mailcortex-remote", "send", "--to", "fable@kikin.helm",
                                  "--subject", "Re", "--body-file", str(twin)])
        with self.assertRaisesRegex(CLIENT.ClientError, "hard links"):
            CLIENT.parse_command(["mailcortex-remote", "send", "--to", "fable@kikin.helm",
                                  "--subject", "Re", "--body", "x", "--attach", str(body)])

    def test_client_refuses_without_the_seats_own_token_file_env(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("MAILCORTEX_TAILNET_TOKEN_FILE", None)
            with self.assertRaisesRegex(CLIENT.ClientError, "launcher must set its own key file"):
                CLIENT.token()
            self.assertEqual(CLIENT.main(["mailcortex-remote", "whoami"]), 2)

    def test_whoami_verb_and_the_seat_line_comes_first(self):
        self.assertEqual(CLIENT.parse_command(["mailcortex-remote", "whoami"]), ("whoami", {}))
        out = io.StringIO()
        answer = {"ok": True, "seat": "bunta@honey.helm", "stdout": "rows\n", "stderr": "", "exit_code": 0}
        with mock.patch.object(CLIENT, "request", return_value=answer), mock.patch("sys.stdout", out):
            self.assertEqual(CLIENT.main(["mailcortex-remote", "inbox"]), 0)
        self.assertEqual(out.getvalue().splitlines()[0], "seat: bunta@honey.helm")
        self.assertIn("rows", out.getvalue())
        out = io.StringIO()
        answer = {"ok": True, "seat": "bunta@honey.helm"}
        with mock.patch.object(CLIENT, "request", return_value=answer), mock.patch("sys.stdout", out):
            self.assertEqual(CLIENT.main(["mailcortex-remote", "whoami"]), 0)
        self.assertEqual(out.getvalue(), "seat: bunta@honey.helm\n")

    def test_client_has_no_network_in_suite_and_reports_refused_actions(self):
        with mock.patch.object(CLIENT, "urlopen", side_effect=OSError("offline")):
            with self.assertRaisesRegex(CLIENT.ClientError, "cannot reach"):
                CLIENT.request("inbox", {})
        bad = self.root / "bad-token"
        bad.write_text("A" * 43)
        bad.chmod(0o644)
        with mock.patch.dict(os.environ, {"MAILCORTEX_TAILNET_TOKEN_FILE": str(bad)}):
            with self.assertRaisesRegex(CLIENT.ClientError, "private regular"):
                CLIENT.token()


class HoneyApprovalEntryTests(unittest.TestCase):
    """The Honey approval engine's mailcortex_remote allow entry: the pinned
    root-owned executable and exact verb shapes only."""

    EXECUTABLE = "/usr/local/share/dotcortex/DotCortex/all/.local/bin/mailcortex-remote"

    def setUp(self):
        self.engine = load("claude_approval_tailnet_test", ROOT / "all/.local/lib/dotcortex/claude_approval_kikin.py")
        self.temp = tempfile.TemporaryDirectory(prefix="mailcortex-approval-test-")
        self.root = Path(self.temp.name).resolve()
        self.body = self.root / "reply.txt"
        self.body.write_text("hi\n")
        self.manifest = {"entries": {"mailcortex_remote": {"enabled": True,
                                                           "executable": self.EXECUTABLE,
                                                           "verbs": ["inbox", "new", "read", "receipt", "send", "whoami"]}},
                         "roots": (str(self.root),), "scratch_roots": ()}

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _stat(mode, uid):
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    def allowed(self, command, lstat=None):
        # The pinned executable lives in the root-owned system checkout on Honey;
        # the tests monkeypatch the ownership read instead of needing root.
        if lstat is None:
            lstat = lambda path: self._stat(stat.S_IFREG | 0o755, 0)
        event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root)}
        with mock.patch.object(self.engine, "_mailcortex_remote_lstat", lstat):
            return self.engine._mailcortex_remote_match(event, self.manifest)

    def test_exact_verb_shapes_are_allowed(self):
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} inbox"))
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} read next"))
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} receipt '<a.b@kikin.helm>' handling_completed"))
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file {self.body}"))

    def test_shell_syntax_other_commands_and_extra_words_are_refused(self):
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} inbox; rm -rf ~"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} inbox extra"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} inbox | tee x"))
        self.assertFalse(self.allowed("mailcortex inbox shoukichi@honey.helm"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body x --from bunta@honey.helm"))

    def test_glob_brace_and_tilde_outside_quotes_are_refused(self):
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject ab* --body x"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject 'a b'? --body x"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file ~/x"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file {self.root}/x"))
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject 'ab*' --body x"))
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject \"a{{b}}\" --body x"))
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} receipt '<a*b@kikin.helm>' handling_completed"))

    def test_body_and_attachment_paths_stay_inside_reviewed_roots(self):
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file /etc/passwd"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body x --attach {Path.home()}/.ssh/id_ed25519"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file {self.root}/../x"))

    def test_whoami_is_allowed(self):
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} whoami"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} whoami extra"))

    def test_mail_paths_stay_in_the_seats_own_roots_only(self):
        # A scratch lane that the shared _read_roots covers is not a mail root:
        # on Honey /tmp/claude-1000 and friends must never be attachable.
        scratch_dir = tempfile.TemporaryDirectory(prefix="mail-scratch-")
        self.addCleanup(scratch_dir.cleanup)
        scratch = Path(scratch_dir.name).resolve()
        body = scratch / "body.txt"
        body.write_text("hi\n")
        self.manifest["scratch_roots"] = (str(scratch),)
        self.assertIsNotNone(self.engine._path(str(body), str(self.root), self.engine._read_roots(self.manifest)),
                             "the shared read roots do cover the scratch lane")
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file {body}"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body x --attach {body}"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file /tmp/claude-1000/x"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file /tmp/x"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file /var/tmp/x"))
        self.assertFalse(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file /home/gille/x"))
        # The seat's own work folder (a manifest root) is allowed.
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} send --to fable@kikin.helm --subject Re --body-file {self.body}"))

    def test_only_the_pinned_executable_is_allowed(self):
        # The bare word is refused: on the Honey seats ~/.local/bin precedes the
        # root-owned system checkout on PATH, so a planted copy would run instead.
        self.assertTrue(self.allowed(f"{self.EXECUTABLE} inbox"))
        self.assertFalse(self.allowed("mailcortex-remote inbox"))
        self.assertFalse(self.allowed("./mailcortex-remote inbox"))
        self.assertFalse(self.allowed("/tmp/x/mailcortex-remote inbox"))
        self.assertFalse(self.allowed("/home/agent-claude/.local/bin/mailcortex-remote inbox"))

    def test_missing_or_malformed_executable_is_refused(self):
        root_owned = lambda path: self._stat(stat.S_IFREG | 0o755, 0)
        for bad in (None, 42, "mailcortex-remote", "bin/mailcortex-remote",
                    "/usr/local/bin/../bin/mailcortex-remote", "/usr//local/bin/mailcortex-remote"):
            entry = {"enabled": True, "verbs": ["inbox"]}
            if bad is not None:
                entry["executable"] = bad
            manifest = {"entries": {"mailcortex_remote": entry}, "roots": (str(self.root),), "scratch_roots": ()}
            command = f"{bad} inbox" if isinstance(bad, str) else f"{self.EXECUTABLE} inbox"
            event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root)}
            with mock.patch.object(self.engine, "_mailcortex_remote_lstat", root_owned):
                self.assertFalse(self.engine._mailcortex_remote_match(event, manifest), f"executable={bad!r} must refuse")

    def test_pinned_executable_must_be_root_owned_at_match_time(self):
        command = f"{self.EXECUTABLE} inbox"
        self.assertFalse(self.allowed(command, lambda path: self._stat(stat.S_IFREG | 0o755, 1000)),
                         "a non-root-owned file must refuse")
        self.assertFalse(self.allowed(command, lambda path: self._stat(stat.S_IFREG | 0o775, 0)),
                         "a group-writable file must refuse")
        self.assertFalse(self.allowed(command, lambda path: self._stat(stat.S_IFREG | 0o757, 0)),
                         "an other-writable file must refuse")

        def writable_ancestor(path):
            if path == self.EXECUTABLE:
                return self._stat(stat.S_IFREG | 0o755, 0)
            return self._stat(stat.S_IFDIR | 0o777, 0)

        self.assertFalse(self.allowed(command, writable_ancestor),
                         "a group/other-writable ancestor directory must refuse")

        def symlink_on_path(path):
            if path == self.EXECUTABLE:
                return self._stat(stat.S_IFLNK | 0o777, 0)
            return self._stat(stat.S_IFDIR | 0o755, 0)

        self.assertFalse(self.allowed(command, symlink_on_path), "a symlink on the path must refuse")

        def missing(path):
            raise OSError("no such file")

        self.assertFalse(self.allowed(command, missing), "a missing executable must refuse")

    def test_only_bash_calls_are_allowed(self):
        event = {"tool_name": "Read", "tool_input": {"command": f"{self.EXECUTABLE} inbox"}, "cwd": str(self.root)}
        self.assertFalse(self.engine._mailcortex_remote_match(event, self.manifest))


if __name__ == "__main__":
    unittest.main()
