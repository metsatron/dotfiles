#!/usr/bin/env python3
"""Copy-exact regression: committed hook export, synthetic dependencies and contacts only.
No live R2D2 imports, subprocess execution, contacts, network, config or session reads.
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

HOOK = Path(os.environ.get("R2D2_TEST_HOOK") or
            Path(__file__).resolve().parents[4] / ".hermes/r2d2/hook_tool.py")


class Directive(Exception):
    def __init__(self, value):
        self.value = value


class CopyExactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="r2d2-copy-exact-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.logs, self.steers, self.bumps, self.other = [], [], set(), []
        self.mode = "active"
        self.payload = {}
        self.r = types.ModuleType("r2d2lib")
        self.r.HOME = self.root
        self.r.SECRET_VAULT = self.root / "unused-synthetic-vault"
        self.r.STATE_DIR = self.root / "state"
        self.r.mode = lambda feature: self.mode if feature == "copy_exact" else "off"
        self.r.log = lambda feature, **fields: self.logs.append((feature, fields))
        self.r.mark_steer = lambda *args: self.steers.append(args)
        self.r.read_payload = lambda: self.payload
        self.r.who = lambda sid: "synthetic-seat"
        self.pf = types.ModuleType("pathfix")
        self.pf.PATH_ARGS = {}
        before_path = list(sys.path)
        try:
            with mock.patch.dict(sys.modules, {"r2d2lib": self.r, "pathfix": self.pf}):
                spec = importlib.util.spec_from_file_location("copy_exact_fixture", HOOK)
                self.h = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(self.h)
        finally:
            sys.path[:] = before_path
        self.h.CONTACTS = self.root / "contacts.json"
        self.h.CONTACTS_CMD = "synthetic-mailcortex"
        self.names = {"atlas-fixture", "birch-unit"}
        def bump(key):
            seen = key in self.bumps
            if seen:
                self.bumps.remove(key)
            else:
                self.bumps.add(key)
            return seen
        self.h.speed_bump = bump
        def out(value=None):
            raise Directive(value or {})
        def block(feature, message, **fields):
            self.r.log(feature, action="block" if self.mode == "active" else "would_block", **fields)
            out({"action": "block", "message": message} if self.mode == "active" else {})
        self.h.out, self.h.block = out, block
        # Preserve real main and changed copy-exact functions; every unrelated hook is inert.
        for name in ("check_loop", "check_fit", "check_risky", "check_missing_commands", "check_writes"):
            setattr(self.h, name, lambda *args, _name=name: self.other.append(_name))
        self.h.fix_terminal_paths = lambda command: None
        self.h.check_literal_paths = lambda *args: None

    def cache(self):
        self.h.CONTACTS.write_text(json.dumps({"ts": self.h.time.time(), "names": sorted(self.names)}))

    def main(self, command, tool="terminal", sid="synthetic-session", **fields):
        self.payload = {"hook_event_name": "pre_tool_call", "tool_name": tool,
                        "tool_input": {"command" if tool == "terminal" else "code": command},
                        "session_id": sid, **fields}
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")):
            try:
                self.h.main()
            except Directive as exc:
                return exc.value
        self.fail("hook did not emit a directive")

    def feature(self, name):
        value = getattr(self.h, name, None)
        self.assertTrue(callable(value), "baseline has no copy-exact " + name)
        return value

    def test_exact_address_and_case_are_unchanged(self):
        self.cache()
        for address in ("atlas-fixture@fixture.helm", "ATLAS-FIXTURE@fixture.helm", "tag+atlas-fixture@fixture.helm"):
            self.assertEqual(self.main("mailcortex-fixture send --to " + address), {})
        self.assertEqual(self.steers, [])

    def test_quoted_equals_and_multiple_exact_addresses(self):
        self.cache()
        for text in ("--to='atlas-fixture@fixture.helm'", '--to "atlas-fixture@fixture.helm,birch-unit@fixture.helm"'):
            self.assertEqual(self.main("mailcortex-fixture send " + text), {})

    def test_ascii_truncation_corrects_and_marks_steering(self):
        self.cache()
        result = self.main("mailcortex-fixture send --to atlas-fixt...")
        self.assertEqual(result.get("action"), "block")
        self.assertIn("atlas-fixture@", result["message"])
        self.assertIn("cut short", result["message"])
        self.assertEqual(self.steers, [("synthetic-session", "terminal")])

    def test_unicode_truncation_corrects(self):
        self.cache()
        result = self.main("mailcortex-fixture send --to atlas-fixt…")
        self.assertEqual(result.get("action"), "block")
        self.assertIn("atlas-fixture@", result["message"])

    def test_near_typo_offers_exact_correction(self):
        self.cache()
        result = self.main("mailcortex-fixture send --to atlas-fixtuer@fixture.helm")
        self.assertEqual(result.get("action"), "block")
        self.assertIn("atlas-fixture@fixture.helm", result["message"])

    def test_bad_domain_is_paused(self):
        self.cache()
        result = self.main("mailcortex-fixture send --to atlas-fixture@fixture.hel")
        self.assertEqual(result.get("action"), "block")
        self.assertIn("atlas-fixture@", result["message"])

    def test_execute_code_routes_through_real_main(self):
        self.cache()
        result = self.main('terminal("mailcortex-fixture send --to atlas-fixt...")', tool="execute_code")
        self.assertEqual(result.get("action"), "block")
        self.assertEqual(self.steers, [("synthetic-session", "execute_code")])

    def test_identical_retry_and_corrected_retry_proceed(self):
        self.cache()
        command = "mailcortex-fixture send --to zzqx-fixture@fixture.helm"
        self.assertEqual(self.main(command).get("action"), "block")
        self.assertEqual(self.main(command), {})
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixture@fixture.helm"), {})
        self.assertIn(("copy_exact", {"action": "let_through", "reason": "unknown", "tool": "terminal"}), self.logs)

    def test_third_identical_call_pauses_again(self):
        self.cache()
        cmd = "mailcortex-fixture send --to atlas-fixt..."
        self.assertEqual(self.main(cmd).get("action"), "block")
        self.assertEqual(self.main(cmd), {})
        self.assertEqual(self.main(cmd).get("action"), "block")

    def test_changed_command_does_not_consume_identical_retry(self):
        self.cache()
        cmd = "mailcortex-fixture send --to atlas-fixt..."
        self.assertEqual(self.main(cmd).get("action"), "block")
        self.assertEqual(self.main(cmd + " --subject synthetic-new").get("action"), "block")
        self.assertEqual(self.main(cmd), {})

    def test_retry_identity_includes_session_and_tool(self):
        self.cache()
        cmd = "mailcortex-fixture send --to atlas-fixt..."
        self.assertEqual(self.main(cmd).get("action"), "block")
        self.assertEqual(self.main(cmd, sid="other-synthetic-session").get("action"), "block")
        self.assertEqual(self.main(cmd, tool="execute_code").get("action"), "block")

    def test_pause_precedes_unrelated_write_checks(self):
        self.cache()
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt...").get("action"), "block")
        self.assertNotIn("check_risky", self.other)
        self.assertNotIn("check_writes", self.other)

    def test_off_and_shadow_modes(self):
        self.cache()
        self.mode = "off"
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt..."), {})
        self.mode = "shadow"
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt..."), {})
        self.assertEqual(self.steers, [])
        self.assertTrue(any(fields.get("action") == "would_block" for _, fields in self.logs))

    def test_nonmail_nonaddress_and_other_tool_do_not_check_contacts(self):
        for tool, command in (("terminal", "printf synthetic --to atlas-fixt..."),
                              ("terminal", "mailcortex-fixture contacts"),
                              ("synthetic-tool", "mailcortex-fixture send --to atlas-fixt...")):
            self.assertEqual(self.main(command, tool=tool), {})
        self.assertEqual(self.logs, [])

    def test_non_pretool_event_is_ignored(self):
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt...", hook_event_name="post_tool_call"), {})

    def test_unknown_and_ambiguous_address_never_invents_single_correction(self):
        problem = self.feature("address_problem")
        reason, message = problem("qqzz-fixture@fixture.helm", self.names)
        self.assertEqual(reason, "unknown")
        self.assertIn("contacts", message)
        reason, message = problem("atlas...", {"atlas-one", "atlas-two"})
        self.assertEqual(reason, "unknown")
        self.assertNotIn("full address is", message)

    def test_cached_contacts_need_no_cli(self):
        self.cache()
        contacts = self.feature("mail_contacts")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("cache must avoid CLI")):
            self.assertEqual(contacts(), self.names)

    def test_synthetic_cli_parsing_cache_mode_and_ttl(self):
        contacts = self.feature("mail_contacts")
        response = types.SimpleNamespace(stdout="  atlas-fixture@fixture.helm\n  birch-unit@fixture.helm\nignored text\n")
        with mock.patch.object(subprocess, "run", return_value=response) as fake:
            self.assertEqual(contacts(), self.names)
            fake.assert_called_once_with(["synthetic-mailcortex", "contacts"], capture_output=True, text=True, timeout=4)
        self.assertEqual(self.h.CONTACTS.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.h.CONTACTS.read_text())["names"], sorted(self.names))
        self.h.CONTACTS.write_text(json.dumps({"ts": 0, "names": ["expired-fixture"]}))
        with mock.patch.object(subprocess, "run", return_value=response):
            self.assertEqual(contacts(), self.names)

    def test_failed_cli_and_empty_contacts_are_inert(self):
        contacts = self.feature("mail_contacts")
        with mock.patch.object(subprocess, "run", side_effect=OSError("synthetic failure")):
            self.assertEqual(contacts(), set())
        self.h.mail_contacts = lambda: set()
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt..."), {})
        self.assertIn(("copy_exact", {"action": "none", "reason": "no_contacts", "tool": "terminal"}), self.logs)

    def test_logs_have_labels_only(self):
        self.cache()
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt...").get("action"), "block")
        self.assertEqual(self.main("mailcortex-fixture send --to atlas-fixt..."), {})
        for _, fields in self.logs:
            self.assertNotIn("@", json.dumps(fields))
            self.assertNotIn("atlas", json.dumps(fields))


if __name__ == "__main__":
    unittest.main(verbosity=2)
