#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path


ROOT = Path(__file__).resolve().parents[5]
COMMAND = ROOT / "all/.local/bin/mailcortex"


def _pid_dead(pid: int) -> bool:
    """True when the pid no longer runs (gone, or reaped to a zombie)."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return True


class MailCortexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.root = self.base / "Mail"
        self.registry = self.base / "seats.json"
        seats = {
            name: {"host": "fixture-host", "mailbox": f"seats/{name}"}
            for name in ("leader", "coordinator", "quota-monitor", "outsider")
        }
        self.registry.write_text(json.dumps({
            "schema": "mailcortex.seats.v1",
            "host": "fixture-host",
            "seats": seats,
            "bbs_alerts": {
                "admiral": "leader",
                "coordinator": "coordinator",
                "emitters": ["quota-monitor"],
            },
        }))
        self.registry.chmod(0o600)
        self.usage_cache = self.base / "codex-v2.json"
        self.env = os.environ | {
            "MAILCORTEX_ROOT": str(self.root),
            "MAILCORTEX_SEAT_REGISTRY": str(self.registry),
            "MAILCORTEX_CODEX_USAGE_CACHE": str(self.usage_cache),
            "MAILCORTEX_RUNTIME": str(self.base / "state"),
        }
        self.address = "reader@node-b.helm"
        self.maildir = self.root / "consorts/reader"
        for leaf in ("tmp", "new", "cur"):
            (self.maildir / leaf).mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def run_command(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(COMMAND), *args],
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_shared_delivery_is_explicit_and_receiver_group_readable(self):
        for leaf in ("tmp", "new"):
            (self.maildir / leaf).chmod(0o3700)
        sent = self.run_command("send", "--from", "writer@node-a.helm", "--to", self.address,
                                "--subject", "shared", "--body", "literal body", "--shared-delivery")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        path = self.maildir / "new" / sent.stdout.strip()
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(path.stat().st_gid, self.maildir.stat().st_gid)
        msg = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        self.assertEqual(msg.get_content().strip(), "literal body")
        private = self.run_command("send", "--from", "writer@node-a.helm", "--to", self.address,
                                   "--subject", "private", "--body", "unchanged")
        self.assertEqual(private.returncode, 0, private.stderr)
        self.assertEqual((self.maildir / "new" / private.stdout.strip()).stat().st_mode & 0o777, 0o600)

    def test_delivery_repairs_inherited_acl_before_publishing(self):
        import importlib.machinery
        import importlib.util
        from unittest import mock

        loader = importlib.machinery.SourceFileLoader("mail_acl_fixture", str(COMMAND))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mail = importlib.util.module_from_spec(spec)
        loader.exec_module(mail)
        for leaf in ("tmp", "new"):
            (self.maildir / leaf).chmod(0o3700)

        for shared in (False, True):
            with self.subTest(shared=shared):
                def set_acl(argv, **options):
                    path = Path(argv[-1])
                    self.assertEqual(path.parent, self.maildir / "tmp")
                    self.assertFalse((self.maildir / "new" / path.name).exists())
                    self.assertIn("m::r--", argv[2])
                    self.assertTrue(options["check"])
                    return subprocess.CompletedProcess(argv, 0)

                argv = ["send", "--from", "writer@node-a.helm", "--to", self.address,
                        "--subject", "fixture", "--body", "body", "--recipient-local-only"]
                if shared:
                    argv.append("--shared-delivery")
                args = mail.build_parser().parse_args(argv)
                # the consort gate also shells out; this test counts subprocess.run for the ACL repair only
                with mock.patch.dict(os.environ, self.env | {"MAILCORTEX_CONSORT_GATE": "off"}), \
                        mock.patch.object(os, "getxattr", return_value=b"inherited ACL"), \
                        mock.patch.object(subprocess, "run", side_effect=set_acl) as repair:
                    self.assertEqual(mail.deliver(args), 0)
                repair.assert_called_once()

    def test_read_by_id_names_the_unreadable_file(self):
        path = self.maildir / "new" / "unreadable-fixture"
        path.write_text("Message-ID: <inaccessible@node.helm>\n\nbody")
        path.chmod(0)
        result = self.run_command("read", self.address, "<inaccessible@node.helm>")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unreadable", result.stderr)
        self.assertIn(path.name, result.stderr)
        self.assertNotIn("message not found", result.stderr)

    def test_shared_delivery_refuses_unprovisioned_directory_before_writing(self):
        sent = self.run_command("send", "--from", "writer@node-a.helm", "--to", self.address,
                                "--subject", "shared", "--body", "literal body", "--shared-delivery")
        self.assertEqual(sent.returncode, 2)
        self.assertIn("shared delivery requires", sent.stderr)
        self.assertEqual(list((self.maildir / "new").iterdir()), [])
        self.assertEqual(list((self.maildir / "tmp").iterdir()), [])

    def test_shared_delivery_refuses_unsafe_leaves_without_partial_mail(self):
        for mode in (0o2700, 0o1700, 0o3707):
            with self.subTest(mode=oct(mode)):
                for leaf in ("tmp", "new"):
                    (self.maildir / leaf).chmod(mode)
                sent = self.run_command("send", "--from", "writer@node-a.helm", "--to", self.address,
                                        "--subject", "refuse", "--body", "body", "--shared-delivery")
                self.assertEqual(sent.returncode, 2, sent.stderr)
                self.assertEqual(list((self.maildir / "new").iterdir()), [])
        (self.maildir / "tmp").rmdir()
        outside = self.base / "outside"
        outside.mkdir(mode=0o3700)
        (self.maildir / "tmp").symlink_to(outside, target_is_directory=True)
        (self.maildir / "new").chmod(0o3700)
        sent = self.run_command("send", "--from", "writer@node-a.helm", "--to", self.address,
                                "--subject", "refuse", "--body", "body", "--shared-delivery")
        self.assertEqual(sent.returncode, 2, sent.stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def post_alert(
        self,
        level: str,
        title: str,
        *,
        body: str = "fixture body",
        expires_at: str = "2999-01-01T00:00:00Z",
        issued_by: str = "coordinator",
        scope: str = "fleet",
        supersedes: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        args = [
            "bbs", "alert", "post", "--issued-by", issued_by,
            "--level", level, "--title", title, "--body", body,
            "--expires-at", expires_at, "--scope", scope,
        ]
        if supersedes:
            args.extend(("--supersedes", supersedes))
        return self.run_command(*args)

    def write_alert_fixture(self, **changes: object) -> dict[str, object]:
        alert: dict[str, object] = {
            "schema": "mailcortex.bbs-alert.v1",
            "level": "notice",
            "title": "Fixture alert",
            "body": "fixture body",
            "issued_by": "coordinator",
            "issued_at": "1999-01-01T00:00:00Z",
            "expires_at": "2000-01-01T00:00:00Z",
            "scope": {"kind": "fleet"},
        }
        alert.update(changes)
        encoded = json.dumps(alert, sort_keys=True, separators=(",", ":")).encode()
        alert_id = hashlib.sha256(encoded).hexdigest()
        alert["id"] = alert_id
        directory = self.root / ".bbs/alerts"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{alert_id}.json").write_text(
            json.dumps(alert, sort_keys=True, separators=(",", ":")) + "\n"
        )
        return alert

    def test_help_is_side_effect_free(self) -> None:
        empty_root = self.base / "absent"
        result = subprocess.run(
            [str(COMMAND), "--help"],
            env=self.env | {"MAILCORTEX_ROOT": str(empty_root)},
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(empty_root.exists())

    def test_provision_is_private_idempotent_and_validates_before_writing(self) -> None:
        root = self.base / "fresh-mail"
        self.env["MAILCORTEX_ROOT"] = str(root)
        invalid = self.run_command("provision", "reader@node-b.helm", "../../escape")
        self.assertEqual(invalid.returncode, 2)
        self.assertFalse(root.exists())
        for _ in range(2):
            result = self.run_command(
                "provision", "reader@node-b.helm", "seat+builder@node-a.helm"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        for directory in (
            root, root / "consorts", root / "consorts/reader",
            root / "seats", root / "seats/builder",
            *(root / "consorts/reader" / leaf for leaf in ("tmp", "new", "cur")),
            *(root / "seats/builder" / leaf for leaf in ("tmp", "new", "cur")),
        ):
            self.assertTrue(directory.is_dir(), directory)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)
        self.assertEqual(list((root / "consorts/reader/new").iterdir()), [])
        sent = self.run_command(
            "send", "--from", "writer@node-a.helm", "--to", "reader@node-b.helm",
            "--subject", "Provisioned", "--body", "hello",
        )
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertEqual(len(list((root / "consorts/reader/new").iterdir())), 1)

    def test_provision_refuses_symlink_address(self) -> None:
        outside = self.base / "outside"
        outside.mkdir()
        for leaf in ("tmp", "new", "cur"):
            (self.maildir / leaf).rmdir()
        self.maildir.rmdir()
        self.maildir.symlink_to(outside, target_is_directory=True)
        result = self.run_command("provision", self.address)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(list(outside.iterdir()), [])

    def test_send_is_atomic_rfc822_delivery(self) -> None:
        result = self.run_command(
            "send",
            "--from", "sender@node-a.helm",
            "--to", self.address,
            "--subject", "First post",
            "--body", "Read LOGS/handoffs/example.md\n",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list((self.maildir / "tmp").iterdir()), [])
        delivered = list((self.maildir / "new").iterdir())
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0].name, result.stdout.strip())
        self.assertEqual(delivered[0].stat().st_mode & 0o777, 0o600)
        message = BytesParser(policy=policy.default).parsebytes(delivered[0].read_bytes())
        self.assertEqual(message["From"], "sender@node-a.helm")
        self.assertEqual(message["To"], self.address)
        self.assertEqual(message["Subject"], "First post")
        self.assertTrue(message["Message-ID"])
        self.assertEqual(message.get_content().strip(), "Read LOGS/handoffs/example.md")
        self.assertFalse(message.is_multipart())
        legacy = type(message)(policy=policy.SMTP)
        for key in ("Date", "From", "To", "Subject", "Message-ID"):
            legacy[key] = message[key]
        legacy.set_content("Read LOGS/handoffs/example.md\n")
        self.assertEqual(delivered[0].read_bytes(), legacy.as_bytes())

    # --- consort reference gate: the check that replaces the instruction (Mètsàtron, 2026-12-19) ---

    def _fake_consort_lint(self, exit_code_for_flag: int = 1) -> dict:
        """A hermetic consort-voice: refuses mail whose judged text contains FLAGGED, and
        records the exact text it was asked to judge. Returns an env that finds it first."""
        fakebin = self.base / "fakebin"
        fakebin.mkdir(exist_ok=True)
        judged_log = self.base / "judged.txt"
        script = fakebin / "consort-voice"
        script.write_text(
            "#!/bin/sh\n"
            f"cat \"$2\" > {judged_log}\n"
            f"if grep -q FLAGGED \"$2\"; then echo \"$2:2: wrong sex for Hermes\"; "
            f"echo 'refused: 1 finding(s)'; exit {exit_code_for_flag}; fi\n"
            "echo 'ok: 1 file(s)'; exit 0\n")
        script.chmod(0o755)
        return self.env | {"PATH": f"{fakebin}:{os.environ['PATH']}"}

    def _send_with(self, env: dict, body: str, subject: str = "Gate probe") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(COMMAND), "send", "--recipient-local-only", "--from", "sender@node-a.helm", "--to", self.address,
             "--subject", subject, "--body", body],
            env=env, text=True, capture_output=True, check=False)

    def _send_file_with(self, env: dict, path: Path, subject: str = "Gate probe") -> subprocess.CompletedProcess[str]:
        """Like _send_with but with --body-file, for bodies too large for one argv string."""
        return subprocess.run(
            [str(COMMAND), "send", "--recipient-local-only", "--from", "sender@node-a.helm", "--to", self.address,
             "--subject", subject, "--body-file", str(path)],
            env=env, text=True, capture_output=True, check=False)

    def test_consort_gate_refuses_a_wrong_sex_and_delivers_nothing(self) -> None:
        env = self._fake_consort_lint()
        result = self._send_with(env, "Line one.\nFLAGGED sentence.\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("consort reference gate rejected send", result.stderr)
        self.assertIn("wrong sex for Hermes", result.stderr)
        self.assertEqual(list((self.maildir / "new").iterdir()), [])
        self.assertEqual(list((self.maildir / "tmp").iterdir()), [])

    def test_consort_gate_delivers_clean_mail_and_judges_subject_and_body(self) -> None:
        env = self._fake_consort_lint()
        result = self._send_with(env, "A clean body.\n", subject="Clean subject")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list((self.maildir / "new").iterdir())), 1)
        judged = (self.base / "judged.txt").read_text()
        self.assertIn("Clean subject", judged)
        self.assertIn("A clean body.", judged)
        flagged_subject = self._send_with(env, "A clean body.\n", subject="FLAGGED subject")
        self.assertNotEqual(flagged_subject.returncode, 0)

    def test_consort_gate_does_not_judge_operator_quotes_and_keeps_line_numbers(self) -> None:
        env = self._fake_consort_lint()
        body = ('OPERATOR-QUOTE: "FLAGGED words he said"\n'
                "AUTHORITY-REF: ROOTS/JSON/operator-rulings.json\n"
                "> FLAGGED quoted reply\n"
                "Plain line.\n")
        result = self._send_with(env, body)
        self.assertEqual(result.returncode, 0, result.stderr)
        judged = (self.base / "judged.txt").read_text().splitlines()
        self.assertNotIn("FLAGGED", "\n".join(judged))
        # subject is line 1; the quote and pointer lines stay in place, quote blanked
        self.assertEqual(judged[4], "Plain line.")

    def test_consort_gate_off_switch_and_missing_or_crashing_lint_do_not_silence_mail(self) -> None:
        env = self._fake_consort_lint()
        self.assertEqual(self._send_with(env | {"MAILCORTEX_CONSORT_GATE": "off"}, "FLAGGED\n").returncode, 0)
        # lint crashes (exit 2): mail still goes, loudly
        crash = self._fake_consort_lint(exit_code_for_flag=2)
        crashed = self._send_with(crash, "FLAGGED\n")
        self.assertEqual(crashed.returncode, 0, crashed.stderr)
        self.assertIn("sending without the consort check", crashed.stderr)
        # no lint anywhere: mail still goes, loudly
        bare_home = self.base / "bare-home"
        bare_home.mkdir()
        bare = self.env | {"PATH": "/usr/bin:/bin", "HOME": str(bare_home)}
        missing = self._send_with(bare, "FLAGGED\n")
        self.assertEqual(missing.returncode, 0, missing.stderr)
        self.assertIn("consort lint not found", missing.stderr)

    def test_real_consort_lint_blocks_the_wrong_he_or_she(self) -> None:
        lint = Path.home() / "HelmCortex/FORGE/bin/consort-voice"
        if not lint.exists():
            self.skipTest("the HelmCortex consort-voice lint is not on this host")
        env = self.env | {"PATH": f"{lint.parent}:{os.environ['PATH']}"}
        wrong = self._send_with(env, "Hermes said he landed it.\n")
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("consort reference gate rejected send", wrong.stderr)
        right = self._send_with(env, "Hermes said she landed it.\n")
        self.assertEqual(right.returncode, 0, right.stderr)

    # --- consort gate review fixes (Honey Badger verdict 2026-12-19, items 1-3, 5-7) ---

    def _recording_lint(self, *, exit_code: int = 0, finding: bool = False,
                        message: str = "", sleep: float = 0.0, child: bool = False) -> dict:
        """A hermetic consort-voice stand-in that records the judged text, the temp
        dir and file it was handed, and its own pid (plus a child's pid when
        child=True). With finding=True it prints a '<path>:<line>:' finding and
        exits exit_code when a judged line holds both NAME and FLAGGED - line
        judging on purpose, so wrapped/encoded/zero-width evasions show up as no
        line holding both words. With message it prints a plain sys.exit-style
        message (a lint fault: missing/invalid/unreadable/empty registry)."""
        fakebin = self.base / f"fakebin-rec-{getattr(self, '_lint_seq', 0) + 1}"
        self._lint_seq = getattr(self, "_lint_seq", 0) + 1
        fakebin.mkdir(exist_ok=True)
        script = fakebin / "consort-voice"
        lines = [
            "#!/usr/bin/env python3",
            "import os, sys, time",
            f"open({str(self.base / 'judged-rec.txt')!r}, 'w').write(open(sys.argv[2]).read())",
            f"open({str(self.base / 'lintdir-rec.txt')!r}, 'w').write(os.path.dirname(sys.argv[2]))",
            f"open({str(self.base / 'lintpid-rec.txt')!r}, 'w').write(str(os.getpid()))",
        ]
        if child:
            lines.append("import subprocess")
            lines.append(f"open({str(self.base / 'lintchild-rec.txt')!r}, 'w').write(str(subprocess.Popen(['sleep', '30']).pid))")
        if sleep:
            lines.append(f"time.sleep({sleep})")
        if finding:
            lines.append("for i, line in enumerate(open(sys.argv[2]).read().splitlines(), 1):")
            lines.append("    if 'NAME' in line and 'FLAGGED' in line:")
            lines.append("        print(f'{sys.argv[2]}:{i}: wrong sex for the consort')")
            lines.append(f"        sys.exit({exit_code})")
        if message:
            lines.append(f"print({message!r}, file=sys.stderr)")
            lines.append(f"sys.exit({exit_code})")
        lines.append("print('ok: 1 file(s)')")
        lines.append("sys.exit(0)")
        script.write_text("\n".join(lines) + "\n")
        script.chmod(0o755)
        return self.env | {"PATH": f"{fakebin}:{os.environ['PATH']}"}

    def _gate_log(self) -> str:
        log = self.base / "state" / "consort-gate.log"
        return log.read_text() if log.exists() else ""

    def test_consort_gate_lint_fault_sends_loudly_and_is_logged(self) -> None:
        # Item 1+2: exit 1 with a plain message (registry missing/invalid/unreadable/empty)
        # is a lint FAULT, not findings: warn loudly, send, and log the outcome.
        env = self._recording_lint(exit_code=1, message="consort-voice: cannot read registry /hub/voices.json: no such file")
        result = self._send_with(env, "A perfectly clean body.\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("rejected send", result.stderr)
        self.assertIn("sending without the consort check", result.stderr)
        self.assertIn("cannot read registry", result.stderr)
        self.assertEqual(len(list((self.maildir / "new").iterdir())), 1)
        log = self._gate_log()
        self.assertIn("lint-fault", log)
        self.assertRegex(log, r"lint-fault\t1$")
        self.assertIn("sender@node-a.helm", log)

    def test_consort_gate_refusal_text_carries_no_override_hint(self) -> None:
        # Item 3: the refusal must not tell the gated model how to defeat the gate.
        env = self._recording_lint(exit_code=1, finding=True)
        result = self._send_with(env, "NAME FLAGGED\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("consort reference gate rejected send", result.stderr)
        self.assertIn("wrong sex for the consort", result.stderr)
        self.assertNotIn("MAILCORTEX_CONSORT_GATE", result.stderr)
        self.assertNotIn("override", result.stderr.lower())

    def test_consort_gate_off_switch_use_is_logged_and_skips_the_lint(self) -> None:
        env = self._recording_lint(exit_code=1, finding=True)
        result = self._send_with(env | {"MAILCORTEX_CONSORT_GATE": "off"}, "NAME FLAGGED\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.base / "judged-rec.txt").exists(), "the off switch must skip the lint entirely")
        self.assertIn("\toff\t", self._gate_log())
        self.assertIn("sender@node-a.helm", self._gate_log())

    def test_consort_gate_unlisted_exit_code_warns_sends_and_logs(self) -> None:
        # Item 5: an exit code other than 0 and 1 is a fault, not findings.
        env = self._recording_lint(exit_code=3, finding=True)
        result = self._send_with(env, "NAME FLAGGED\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sending without the consort check", result.stderr)
        self.assertNotIn("rejected send", result.stderr)
        self.assertRegex(self._gate_log(), r"lint-fault\t3$")

    def test_consort_gate_timeout_kills_the_whole_process_group_and_logs(self) -> None:
        # Item 5: start_new_session + killpg on timeout, stdin=DEVNULL; the lint's
        # grandchild must die with it, the send warns and goes, and it is logged.
        env = (self._recording_lint(exit_code=1, finding=True, sleep=30.0, child=True)
               | {"MAILCORTEX_CONSORT_LINT_TIMEOUT": "1"})
        started = time.monotonic()
        result = self._send_with(env, "clean body\n")
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("timed out", result.stderr)
        self.assertIn("sending without the consort check", result.stderr)
        self.assertLess(elapsed, 15)
        self.assertIn("lint-timeout", self._gate_log())
        self.assertTrue(_pid_dead(int((self.base / "lintpid-rec.txt").read_text())), "the lint survived the timeout")
        self.assertTrue(_pid_dead(int((self.base / "lintchild-rec.txt").read_text())),
                       "the grandchild survived: no process-group kill")
        self.assertFalse(Path((self.base / "lintdir-rec.txt").read_text()).exists(), "temp dir left behind")

    def test_consort_gate_temp_dir_is_cleaned_on_success_finding_and_fault(self) -> None:
        # Item 5: the mode-0700 mkdtemp holding the judged mail is removed on
        # every path (clean, finding, fault).
        for env, body, refused in (
            (self._recording_lint(exit_code=0), "clean body\n", False),
            (self._recording_lint(exit_code=1, finding=True), "NAME FLAGGED\n", True),
            (self._recording_lint(exit_code=1, message="consort-voice: registry has no entries"), "clean body\n", False),
        ):
            result = self._send_with(env, body)
            self.assertEqual(bool(result.returncode), refused, result.stderr)
            self.assertFalse(Path((self.base / "lintdir-rec.txt").read_text()).exists(),
                             "temp dir left behind after the lint ran")

    def test_consort_gate_oversize_body_is_refused_not_skipped_and_is_logged(self) -> None:
        # Item 5: a body too big to lint in time is REFUSED (never silently
        # skipped), and the refusal is logged. Cap: CONSORT_LINT_MAX_TEXT_BYTES.
        env = self._recording_lint(exit_code=0)
        big = self.base / "big-body.txt"
        big.write_text("x" * (8 * 1024 * 1024 + 1))
        result = subprocess.run(
            [str(COMMAND), "send", "--recipient-local-only", "--from", "sender@node-a.helm",
             "--to", self.address, "--subject", "big", "--body-file", str(big)],
            env=env, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("rejected send", result.stderr)
        self.assertIn("too large to lint", result.stderr)
        self.assertEqual(list((self.maildir / "new").iterdir()), [])
        self.assertFalse((self.base / "judged-rec.txt").exists(), "an oversize mail must not reach the lint")
        self.assertIn("oversize", self._gate_log())

    def test_consort_gate_judges_wrapped_zero_width_fullwidth_and_encoded_text(self) -> None:
        # Item 6: the lint judges an NFKC-normalised copy with Cf/Cc stripped,
        # wrapped lines joined (a lowercase continuation, N1), and the RFC 2047
        # subject decoded.
        env = self._recording_lint(exit_code=1, finding=True)
        wrapped = self._send_with(env, "NAME said\nit FLAGGED here.\n")
        self.assertNotEqual(wrapped.returncode, 0, "a sentence wrapped across two lines went unjudged")
        self.assertIn("line 2", wrapped.stderr)
        self.assertNotEqual(self._send_with(env, "NA\u200bME FLAGGED.\n").returncode, 0,
                            "a zero-width character inside the name dodged the lint")
        self.assertNotEqual(self._send_with(env, "ＮＡＭＥ FLAGGED.\n").returncode, 0,
                            "fullwidth lookalikes dodged the lint")
        encoded = "=?utf-8?q?=4E=41=4D=45=20=46=4C=41=47=47=45=44?="
        self.assertNotEqual(self._send_with(env, "plain body.\n", subject=encoded).returncode, 0,
                            "an RFC 2047 encoded subject dodged the lint")

    def test_consort_gate_judging_copy_leaves_the_sent_mail_byte_for_byte_unchanged(self) -> None:
        # Item 6: normalisation touches only the judging copy; the delivered mail
        # keeps the original bytes/text.
        env = self._recording_lint(exit_code=0)
        body = "Ｈｅｌｌｏ wörld\u200b — clean prose.\nsecond line\n"
        subject = "=?utf-8?q?=C3=9Cber=20w=C3=B6rld?="
        result = self._send_with(env, body, subject=subject)
        self.assertEqual(result.returncode, 0, result.stderr)
        delivered = self.maildir / "new" / result.stdout.strip()
        message = BytesParser(policy=policy.default).parsebytes(delivered.read_bytes())
        # policy.SMTP serialises with CRLF; the gate must not alter the text itself
        self.assertEqual(message.get_content().replace("\r\n", "\n"), body)
        self.assertEqual(str(message["Subject"]), "Über wörld")
        judged = (self.base / "judged-rec.txt").read_text()
        self.assertIn("Hello", judged, "the lint must see the NFKC-folded copy")
        self.assertNotIn("Ｈｅｌｌｏ", judged)

    def test_consort_gate_quote_line_never_hides_the_prose_around_it(self) -> None:
        # Item 7: an OPERATOR-QUOTE line and its AUTHORITY-REF pointer are blanked
        # as individual lines, so the wrapped prose after them is still judged.
        env = self._recording_lint(exit_code=1, finding=True)
        body = ('OPERATOR-QUOTE: "NAME FLAGGED verbatim words"\n'
                "AUTHORITY-REF: ROOTS/JSON/operator-rulings.json\n"
                "NAME said\n"
                "the FLAGGED prose.\n")
        result = self._send_with(env, body)
        self.assertNotEqual(result.returncode, 0, "the prose after the citation block went unjudged")
        judged = (self.base / "judged-rec.txt").read_text().splitlines()
        self.assertEqual(judged[1], "", "the OPERATOR-QUOTE line must be blanked")
        self.assertEqual(judged[2], "", "the AUTHORITY-REF pointer of the quote block must be blanked")
        self.assertNotIn("verbatim words", "\n".join(judged))
        self.assertIn("NAME said the FLAGGED prose.", "\n".join(judged),
                      "the wrapped prose must be joined and judged, not hidden by the quote")

    # --- consort gate round two (Honey Badger verdict 2026-12-19 r2: B1, B2, N1, N2, mutants) ---

    def _load_mail(self, name: str = "mailcortex_gate_fixture"):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader(name, str(COMMAND))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    def test_consort_gate_size_cap_is_about_one_mib_and_refuses_above_it(self) -> None:
        # B1: the cap is calibrated to ~1 MiB (the lint costs ~6.6 s per 1.1 MB of
        # one-sentence lines, so the old 8 MiB cap let a 3.6 MB body blow the 20 s
        # budget, time out, and be SENT unjudged). Above the cap the mail is
        # REFUSED, never sent unlinted; below it the lint still runs.
        env = self._recording_lint(exit_code=0)
        under = self.base / "under-cap.txt"
        under.write_text("word word.\n" * 40000)  # ~440 KB, under the cap
        result = self._send_file_with(env, under, subject="under")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.base / "judged-rec.txt").exists(), "an under-cap mail must reach the lint")
        (self.base / "judged-rec.txt").unlink()
        over = self.base / "over-cap.txt"
        over.write_text("x" * (1024 * 1024 + 1))
        result = self._send_file_with(env, over, subject="over")
        self.assertEqual(result.returncode, 2)
        self.assertIn("rejected send", result.stderr)
        self.assertIn("too large to lint", result.stderr)
        self.assertIn("split", result.stderr)
        self.assertIn("attachment", result.stderr)
        self.assertFalse((self.base / "judged-rec.txt").exists(), "an oversize mail must not reach the lint")
        self.assertEqual(len(list((self.maildir / "new").iterdir())), 1, "only the under-cap mail was delivered")
        self.assertIn("oversize", self._gate_log())

    def test_consort_gate_timeout_on_a_large_body_refuses_and_tells_the_sender_to_split(self) -> None:
        # B1: a lint timeout on a body above CONSORT_LINT_TIMEOUT_REFUSE_BYTES is
        # an evasion attempt, not a wedged lint: REFUSE (do not send), log
        # lint-timeout-refused, and tell the sender to split the mail or use an
        # attachment. A SMALL body that times out still warns loudly and sends.
        env = (self._recording_lint(exit_code=1, finding=True, sleep=30.0)
               | {"MAILCORTEX_CONSORT_LINT_TIMEOUT": "1"})
        big = self.base / "big-timeout.txt"
        big.write_text("word word\n" * 30000)  # ~300 KB: above the small threshold, under the 1 MiB cap
        result = self._send_file_with(env, big, subject="big")
        self.assertNotEqual(result.returncode, 0, "a timed-out lint on a large body must refuse, not send")
        self.assertIn("rejected send", result.stderr)
        self.assertIn("split", result.stderr)
        self.assertIn("attachment", result.stderr)
        self.assertEqual(list((self.maildir / "new").iterdir()), [])
        self.assertIn("lint-timeout-refused", self._gate_log())
        small = self._send_with(env, "clean body\n")
        self.assertEqual(small.returncode, 0, small.stderr)
        self.assertIn("sending without the consort check", small.stderr)
        self.assertIn("lint-timeout", self._gate_log())

    def test_judging_copy_is_linear_and_inside_the_gate_budget(self) -> None:
        # B2: _judging_copy builds each paragraph as a list and joins once, so a
        # body of many lines without final punctuation is linear, not quadratic
        # (3.9 MB used to take 24.8 s before the lint even started); and the
        # bounded wrapper refuses instead of stalling when the budget is blown.
        from unittest import mock
        mail = self._load_mail("mailcortex_b2_fixture")
        body = "alpha beta gamma\n" * 150000  # ~2.7 MB, no final punctuation
        started = time.monotonic()
        judged, line_map = mail._judging_copy("Subject", body)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0,
                        f"judging {len(body)} bytes took {elapsed:.1f}s: the buffer grew quadratically")
        lines = judged.splitlines()
        self.assertEqual(lines[0], "Subject")
        self.assertEqual(len(lines), 2, "all unpunctuated lines join into one wrapped line")
        self.assertEqual(line_map, [1, 2])
        self.assertTrue(lines[1].startswith("alpha beta gamma alpha beta gamma"))
        with mock.patch.object(mail, "_judging_copy",
                               side_effect=lambda s, b: time.sleep(3) or ("x\n", [1])):
            started = time.monotonic()
            with self.assertRaises(mail.MailCortexError) as caught:
                mail._judging_copy_bounded("Subject", "body\n", 0.5)
            self.assertLess(time.monotonic() - started, 2.5,
                            "the bounded wrapper must give up at the deadline, not run past it")
            self.assertIn("split", str(caught.exception))
            self.assertIn("attachment", str(caught.exception))

    def test_consort_lint_timeout_env_is_clamped_to_1_to_60(self) -> None:
        # N2: MAILCORTEX_CONSORT_LINT_TIMEOUT is clamped to 1..60 inside
        # try/except; garbage must not crash the command ('abc' used to raise at
        # import) nor disable the lint ('0' used to time out instantly).
        from unittest import mock
        clean = {k: v for k, v in os.environ.items() if k != "MAILCORTEX_CONSORT_LINT_TIMEOUT"}
        with mock.patch.dict(os.environ, clean, clear=True):
            mail = self._load_mail("mailcortex_n2_fixture")
            self.assertEqual(mail.CONSORT_LINT_TIMEOUT_SECONDS, 20.0)
            self.assertEqual(mail._consort_lint_timeout(), 20.0)
        cases = [("abc", 20.0), ("", 20.0), ("inf", 20.0), ("-inf", 20.0), ("nan", 20.0),
                 ("0", 1.0), ("-5", 1.0), ("0.2", 1.0), ("1", 1.0), ("7.5", 7.5),
                 ("60", 60.0), ("61", 60.0), ("3600", 60.0), ("20", 20.0)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"MAILCORTEX_CONSORT_LINT_TIMEOUT": raw}):
                    self.assertEqual(mail._consort_lint_timeout(), expected)

    def test_consort_lint_timeout_garbage_never_crashes_or_disables_the_lint(self) -> None:
        # N2 behavioural: "abc"/"inf"/"nan" used to crash the send and "0" used
        # to time out instantly and fail open; each must still run the lint and
        # refuse a wrong-pronoun body.
        for raw in ("abc", "inf", "nan", "0"):
            with self.subTest(raw=raw):
                env = (self._recording_lint(exit_code=1, finding=True, sleep=0.5)
                       | {"MAILCORTEX_CONSORT_LINT_TIMEOUT": raw})
                result = self._send_with(env, "NAME FLAGGED\n")
                self.assertNotEqual(result.returncode, 0, f"timeout={raw!r} must not fail open")
                self.assertIn("consort reference gate rejected send", result.stderr)
                self.assertEqual(list((self.maildir / "new").iterdir()), [])

    def test_consort_lint_stdin_is_devnull_and_the_default_timeout_is_20(self) -> None:
        # Mutant guards (round two): the lint must be spawned with stdin=DEVNULL
        # (an inherited stdin, stdin=None, must die) and the default budget must
        # stay 20 s (a 3600 default must die).
        from unittest import mock
        clean = {k: v for k, v in os.environ.items() if k != "MAILCORTEX_CONSORT_LINT_TIMEOUT"}
        with mock.patch.dict(os.environ, clean, clear=True):
            mail = self._load_mail("mailcortex_mutant_fixture")
            self.assertEqual(mail.CONSORT_LINT_TIMEOUT_SECONDS, 20.0)
            self.assertEqual(mail._consort_lint_timeout(), 20.0)
        fakebin = self.base / "fakebin-stdin"
        fakebin.mkdir(exist_ok=True)
        marker = self.base / "stdin-open.txt"
        script = fakebin / "consort-voice"
        script.write_text(
            "#!/bin/sh\n"
            f'if [ "$(readlink /proc/self/fd/0 2>/dev/null)" != "/dev/null" ]; then touch {marker}; fi\n'
            "exit 0\n")
        script.chmod(0o755)
        env = self.env | {"PATH": f"{fakebin}:{os.environ['PATH']}"}
        result = subprocess.run(
            [str(COMMAND), "send", "--recipient-local-only", "--from", "sender@node-a.helm",
             "--to", self.address, "--subject", "stdin", "--body", "clean body\n"],
            env=env, text=True, capture_output=True, check=False, stdin=subprocess.PIPE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists(),
                         "the lint must run with stdin closed (DEVNULL), not inherited from the sender")

    def test_consort_gate_wrapped_continuations_join_regardless_of_case_except_bullets_and_name_rows(self) -> None:
        # Round three (HB verdict r3, N1 regression): the lowercase-join test
        # looked at the RAW first character of the continuation, so an indented,
        # quote-led or capitalised wrap was no longer joined and was SENT with
        # the wrong pronoun. Rule now: a continuation joins when the previous
        # line does not end a sentence (. ! ? :, heading or bare marker), no
        # matter its case, after stripping leading whitespace and opening
        # quote/bracket characters - but a line starting with a bullet or a
        # "Name:" row marker never joins, so the N1 false positives stay allowed.
        env = self._recording_lint(exit_code=1, finding=True)
        # wraps that MUST be joined and therefore refused (the line holds both
        # NAME and FLAGGED only after joining):
        refused_bodies = (
            "- NAME finished the branch and\n  then FLAGGED pushed it.\n",  # indented wrap
            "NAME said\n\"FLAGGED landed it\"",                              # quote-led wrap
            "NAME finished and\nFLAGGED pushed it.\n",                       # capitalised wrap
            "NAME said\nit FLAGGED here.\n",                                 # lowercase control
        )
        for body in refused_bodies:
            with self.subTest(body=body):
                result = self._send_with(env, body)
                self.assertNotEqual(result.returncode, 0,
                                    f"a wrapped continuation must be joined and refused: {result.stderr}")
                self.assertEqual(list((self.maildir / "new").iterdir()), [])
                judged = (self.base / "judged-rec.txt").read_text()
                self.assertIn("NAME", judged)
                self.assertEqual(len([line for line in judged.splitlines() if line]), 2,
                                 "subject plus one joined body line")
        # lines that must NOT be joined, so each is judged alone and the mail
        # is SENT (the N1 false-positive cases):
        allowed_bodies = (
            "- NAME landed the branch\n- The client FLAGGED ok.\n",   # bullet never joins
            "NAME: landed\nGillean: FLAGGED approved.\n",             # "Name:" row never joins
            "NAME landed.\nThe client FLAGGED it.\n",                 # previous line ends a sentence
            "Status of NAME\nThe client FLAGGED agreed.\n",            # plain heading never absorbs a capitalised line (r4)
        )
        delivered = 0
        for body in allowed_bodies:
            with self.subTest(body=body):
                result = self._send_with(env, body)
                self.assertEqual(result.returncode, 0,
                                 f"a bullet/row/sentence-ending line must not be joined and refused: {result.stderr}")
                delivered += 1
                self.assertEqual(len(list((self.maildir / "new").iterdir())), delivered)
                judged = (self.base / "judged-rec.txt").read_text().splitlines()
                self.assertEqual(len([line for line in judged if line]), 3,
                                 "subject plus two unjoined body lines")

    def test_consort_gate_heading_like_line_never_absorbs_a_capitalised_continuation(self) -> None:
        # Round four (HB verdict r4 blocker): a short unpunctuated line that ends
        # in an ordinary word is a heading or a label ("Status of Ecco"), and a
        # capitalised next line ("The client said she agreed." - the pronoun
        # refers to the client) must NOT join it: the parent SENT that mail.
        # A capital-led continuation joins ONLY when the previous line does not
        # end a sentence AND either ends with a continuation word, a comma or a
        # semicolon, or is long enough to be a hard wrap (60+ characters).
        env = self._recording_lint(exit_code=1, finding=True)
        # heading-like previous lines: the capitalised continuation must NOT
        # join, so each line is judged alone (NAME and FLAGGED never share a
        # line) and the mail is SENT:
        allowed_bodies = (
            "Status of NAME\nThe client FLAGGED agreed.\n",            # the exact r4 control
            "NAME " + "w" * 54 + "\nThe client FLAGGED agreed.\n",       # 59 chars: too short for a hard wrap
        )
        delivered = 0
        for body in allowed_bodies:
            with self.subTest(body=body):
                result = self._send_with(env, body)
                self.assertEqual(result.returncode, 0,
                                 f"a heading-like line must not absorb a capitalised continuation: {result.stderr}")
                delivered += 1
                self.assertEqual(len(list((self.maildir / "new").iterdir())), delivered)
                judged = (self.base / "judged-rec.txt").read_text().splitlines()
                self.assertEqual(len([line for line in judged if line]), 3,
                                 "subject plus two unjoined body lines")
        # previous lines that cannot stand alone: the capitalised continuation
        # MUST join, so the joined line holds both NAME and FLAGGED and the mail
        # is REFUSED:
        refused_bodies = (
            "NAME finished the branch,\nFLAGGED pushed it.\n",        # comma ends the previous line
            "NAME finished the branch;\nFLAGGED pushed it.\n",        # semicolon ends the previous line
            "NAME " + "w" * 55 + "\nFLAGGED pushed it.\n",            # 60 chars: a hard wrap
        )
        for body in refused_bodies:
            with self.subTest(body=body):
                result = self._send_with(env, body)
                self.assertNotEqual(result.returncode, 0,
                                    f"a continuation after a comma/semicolon/long line must be joined and refused: {result.stderr}")
                self.assertEqual(len(list((self.maildir / "new").iterdir())), delivered,
                                 "a refused mail must deliver nothing")
                judged = (self.base / "judged-rec.txt").read_text()
                self.assertIn("NAME", judged)
                self.assertEqual(len([line for line in judged.splitlines() if line]), 2,
                                 "subject plus one joined body line")

    def test_consort_gate_wrap_tail_search_is_linear_on_a_long_letter_run(self) -> None:
        # Round five (HB verdict r5 blocker): `re.search(r"[A-Za-z]+$", stripped_prev)`
        # is quadratic on a long run of letters that ends in a non-letter (10 s at
        # 80k letters, ~41 s on a 150 KB body), holds the GIL, and so froze the
        # send and the in-process seat-watcher loop. Only the last 40 characters
        # can hold a continuation word (the longest is 7 letters), so the tail
        # search is bounded. A 100k-letter line must finish well under a second,
        # and the decision for ordinary lines must not change.
        mail = self._load_mail("mailcortex_wrap_tail_fixture")
        previous = "a" * 100_000 + "1"
        started = time.monotonic()
        joined = mail._wraps_onto_previous(previous, "The client agreed.")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0, f"tail search took {elapsed:.2f}s on a 100k-letter line")
        self.assertTrue(joined, "a 100k-character previous line is long enough to be a hard wrap")
        # a short line ending in a continuation word still joins; a short heading still does not
        self.assertTrue(mail._wraps_onto_previous("NAME finished the branch and", "She pushed it."))
        self.assertFalse(mail._wraps_onto_previous("Status of NAME", "The client agreed."))

    def test_consort_gate_size_cap_is_exact_at_1048576_bytes(self) -> None:
        # Round three (HB verdict r3, mutant guard): the 1 MiB cap is exact -
        # exactly CONSORT_LINT_MAX_TEXT_BYTES (1048576) bytes of subject plus
        # newline plus body is still judged, one byte more is refused. The gate
        # counts f"{subject}\\n{body}", so with subject "cap" (3 bytes) the body
        # file must hold 1048576 - 4 or 1048577 - 4 bytes.
        env = self._recording_lint(exit_code=0)
        exact = self.base / "cap-exact.txt"
        exact.write_text("x" * (1048576 - 4), encoding="utf-8")
        result = self._send_file_with(env, exact, subject="cap")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.base / "judged-rec.txt").exists(),
                        "exactly 1048576 bytes must still reach the lint")
        (self.base / "judged-rec.txt").unlink()
        over = self.base / "cap-over.txt"
        over.write_text("x" * (1048577 - 4), encoding="utf-8")
        result = self._send_file_with(env, over, subject="cap")
        self.assertEqual(result.returncode, 2)
        self.assertIn("rejected send", result.stderr)
        self.assertIn("too large to lint", result.stderr)
        self.assertFalse((self.base / "judged-rec.txt").exists(),
                         "1048577 bytes must not reach the lint")
        self.assertEqual(len(list((self.maildir / "new").iterdir())), 1,
                         "only the exactly-1-MiB mail was delivered")
        self.assertIn("oversize", self._gate_log())

    def test_consort_gate_size_cap_counts_bytes_not_characters(self) -> None:
        # Round three (HB verdict r3, mutant guard): the cap counts BYTES, not
        # characters - a multibyte body just under 1 MiB in characters but over
        # in bytes is refused. 350000 euro signs are 350002 characters (under
        # the cap) but 1050002 bytes (over it).
        env = self._recording_lint(exit_code=0)
        multibyte = self.base / "multibyte-over.txt"
        multibyte.write_text("€" * 350000, encoding="utf-8")
        self.assertLess(len("m\n" + "€" * 350000), 1048576,
                        "the character count must be under the cap for this probe")
        result = self._send_file_with(env, multibyte, subject="m")
        self.assertEqual(result.returncode, 2)
        self.assertIn("rejected send", result.stderr)
        self.assertIn("too large to lint", result.stderr)
        self.assertFalse((self.base / "judged-rec.txt").exists(),
                         "over the cap in bytes must be refused even when under in characters")
        self.assertIn("oversize", self._gate_log())
        # control: the same character count of single-byte ASCII is judged
        ascii_body = self.base / "ascii-same-chars.txt"
        ascii_body.write_text("x" * 350000, encoding="utf-8")
        result = self._send_file_with(env, ascii_body, subject="m")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.base / "judged-rec.txt").exists())

    def test_consort_gate_timeout_refuse_threshold_is_exact_at_262144_bytes(self) -> None:
        # Round three (HB verdict r3, mutant guard): a lint timeout refuses only
        # ABOVE CONSORT_LINT_TIMEOUT_REFUSE_BYTES (262144) - exactly 262144 bytes
        # of subject plus newline plus body still warns loudly and sends, one
        # byte more is refused. With subject "t" (1 byte) the body file must
        # hold 262144 - 2 or 262145 - 2 bytes.
        env = (self._recording_lint(exit_code=1, finding=True, sleep=30.0)
               | {"MAILCORTEX_CONSORT_LINT_TIMEOUT": "1"})
        at = self.base / "timeout-at.txt"
        at.write_text("x" * (262144 - 2), encoding="utf-8")
        result = self._send_file_with(env, at, subject="t")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sending without the consort check", result.stderr)
        self.assertIn("lint-timeout", self._gate_log())
        self.assertNotIn("lint-timeout-refused", self._gate_log(),
                         "exactly 262144 bytes must not be timeout-refused")
        over = self.base / "timeout-over.txt"
        over.write_text("x" * (262145 - 2), encoding="utf-8")
        result = self._send_file_with(env, over, subject="t")
        self.assertEqual(result.returncode, 2)
        self.assertIn("rejected send", result.stderr)
        self.assertIn("split", result.stderr)
        self.assertIn("lint-timeout-refused", self._gate_log())
        self.assertEqual(len(list((self.maildir / "new").iterdir())), 1,
                         "only the exactly-256-KiB timed-out mail was sent")

    def test_consort_lint_gets_only_the_remaining_budget_after_the_judging_copy(self) -> None:
        # Round three (HB verdict r3, mutant guard): the lint must be spawned
        # with the budget still REMAINING after the judging copy ran, not the
        # full budget - the whole gate (judging copy plus lint) stays inside one
        # budget (round two, B2).
        from unittest import mock
        mail = self._load_mail("mailcortex_r3_budget_fixture")
        fakebin = self.base / "fakebin-budget"
        fakebin.mkdir(exist_ok=True)
        script = fakebin / "consort-voice"
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        recorded: list = []

        def spy(command, path, timeout=None):
            recorded.append(timeout)
            return 0, "", "", False

        env = self.env | {"PATH": f"{fakebin}:{os.environ['PATH']}"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mail, "CONSORT_LINT_TIMEOUT_SECONDS", 3.0), \
                mock.patch.object(mail, "_run_consort_lint", side_effect=spy), \
                mock.patch.object(mail, "_judging_copy",
                                  side_effect=lambda s, b: (time.sleep(1.5), ("x\n", [1]))[1]):
            mail._enforce_consort_references("Subject", "body\n", sender="sender@node-a.helm")
        self.assertEqual(len(recorded), 1, "the lint must run exactly once")
        self.assertIsNotNone(recorded[0])
        self.assertGreater(recorded[0], 0.5)
        self.assertLess(recorded[0], 2.5,
                        f"the lint must get the remaining budget (~1.5s of 3s after the judging copy), "
                        f"not the full budget: got {recorded[0]}")

    def test_consort_gate_actual_delivery_budget_exhaustion_refuses_and_is_logged(self) -> None:
        # Round four (HB verdict r4 coverage gap): a REAL send through the gate
        # whose judging copy eats most of the gate's 3 s budget (1 MB of
        # joinable lines takes well over 1 s to judge), so the lint gets only the
        # REMAINDER - and a lint that would finish inside the FULL budget
        # (sleeps 2.8 s < 3 s) but not inside the remainder (~1.9 s). The mail
        # must be REFUSED (never delivered) and the refusal logged; a mutant that
        # hands the lint the full budget instead of the remainder lets the lint
        # finish (exit 0) and SENDS the mail, failing this test.
        env = (self._recording_lint(exit_code=0, sleep=2.8)
               | {"MAILCORTEX_CONSORT_LINT_TIMEOUT": "3"})
        body = self.base / "budget-exhaust.txt"
        body.write_text("x\n" * 500000, encoding="utf-8")  # 1,000,000 bytes: under the 1 MiB cap, over 256 KiB
        result = self._send_file_with(env, body, subject="budget")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("rejected send", result.stderr)
        self.assertIn("split", result.stderr)
        self.assertEqual(list((self.maildir / "new").iterdir()), [],
                         "a budget-exhausted mail must not be delivered")
        self.assertIn("refused", self._gate_log())

    def test_consort_gate_judging_copy_blowing_the_whole_budget_refuses_and_is_logged(self) -> None:
        # Round four: when the judging copy alone consumes the WHOLE budget the
        # lint gets no remaining time at all - the send is REFUSED (never sent
        # unjudged) and the refusal is logged like every other non-clean gate
        # outcome (before this round it was not auditable in consort-gate.log).
        from unittest import mock
        mail = self._load_mail("mailcortex_r4_judging_fixture")
        fakebin = self.base / "fakebin-r4"
        fakebin.mkdir(exist_ok=True)
        script = fakebin / "consort-voice"
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        env = self.env | {"PATH": f"{fakebin}:{os.environ['PATH']}"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(mail, "CONSORT_LINT_TIMEOUT_SECONDS", 2.0), \
                mock.patch.object(mail, "_judging_copy",
                                  side_effect=lambda s, b: (time.sleep(5.0), ("x\n", [1]))[1]):
            with self.assertRaises(mail.MailCortexError) as caught:
                mail._enforce_consort_references("Subject", "body\n", sender="sender@node-a.helm")
        self.assertIn("too large to judge", str(caught.exception))
        self.assertIn("split", str(caught.exception))
        self.assertIn("judging-budget-refused", self._gate_log(),
                      "a judging-copy budget refusal must be logged in consort-gate.log")

    def test_attachments_roundtrip_and_plain_body_remains_readable(self) -> None:
        audio = self.base / "note.ogg"
        unknown = self.base / "raw.unknown-mailcortex"
        audio.write_bytes(b"OggS\x00original")
        unknown.write_bytes(b"\x00\xffraw")
        sent = self.run_command("send", "--from", "sender@node-a.helm",
                                "--to", self.address, "--subject", "voice",
                                "--body", "transcript", "--attach", str(audio),
                                "--attach", str(unknown))
        self.assertEqual(sent.returncode, 0, sent.stderr)
        path = self.maildir / "new" / sent.stdout.strip()
        msg = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        self.assertEqual(msg.get_content_type(), "multipart/mixed")
        self.assertEqual(list(msg.iter_parts())[0].get_content_type(), "text/plain")
        parts = list(msg.iter_attachments())
        self.assertEqual([p.get_filename() for p in parts], [audio.name, unknown.name])
        self.assertEqual(parts[0].get_payload(decode=True), audio.read_bytes())
        self.assertEqual(parts[1].get_payload(decode=True), unknown.read_bytes())
        self.assertEqual(parts[1].get_content_type(), "application/octet-stream")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list((self.maildir / "tmp").iterdir()), [])
        read = self.run_command("read", self.address, path.name)
        self.assertIn("\n\ntranscript\n", read.stdout)

    def test_attachment_refusals_never_deliver_partial_mail(self) -> None:
        regular = self.base / "small"
        regular.write_bytes(b"a")
        link = self.base / "link"
        link.symlink_to(regular)
        fifo = self.base / "fifo"
        os.mkfifo(fifo)
        huge = self.base / "huge"
        with huge.open("wb") as stream:
            stream.truncate(25 * 1024 * 1024)
        for bad in (self.base / "absent", link, self.base, fifo, huge):
            sent = self.run_command("send", "--from", "sender@node-a.helm",
                                    "--to", self.address, "--subject", "bad",
                                    "--body", "hello", "--attach", str(regular),
                                    "--attach", str(bad))
            self.assertEqual(sent.returncode, 2, (bad, sent.stderr))
            for leaf in ("tmp", "new"):
                self.assertEqual(list((self.maildir / leaf).iterdir()), [])

    def test_inbox_lists_and_read_moves_to_cur(self) -> None:
        sent = self.run_command(
            "send",
            "--from", "sender@node-a.helm",
            "--to", self.address,
            "--subject", "Move me",
            "--body", "hello",
        )
        name = sent.stdout.strip()
        listing = self.run_command("inbox", self.address)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertIn(f"new\t{name}\t", listing.stdout)
        read = self.run_command("read", self.address, name)
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertIn("Subject: Move me", read.stdout)
        self.assertIn("\n\nhello\n", read.stdout)
        self.assertFalse((self.maildir / "new" / name).exists())
        self.assertTrue((self.maildir / "cur" / (name + ":2,S")).exists())

    def test_inbox_skips_in_flight_sync_temp_files(self) -> None:
        (self.maildir / "new" / ".syncthing.123.host.tmp").write_bytes(b"Subject: partial\n\n")
        listing = self.run_command("inbox", self.address)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertNotIn(".syncthing", listing.stdout)

    def test_namespaces_and_input_guards(self) -> None:
        for address, expected in (
            ("writer@node-a.helm", "consorts/writer"),
            ("consort+writer@node-a.helm", "consorts/writer"),
            ("seat+builder@node-a.helm", "seats/builder"),
            ("machine+node-b@node-a.helm", "machines/node-b"),
            ("sanctuary+cde@node-a.helm", "sanctuaries/cde"),
        ):
            target = self.root / expected
            for leaf in ("tmp", "new", "cur"):
                (target / leaf).mkdir(parents=True, exist_ok=True)
            result = self.run_command("inbox", address)
            self.assertEqual(result.returncode, 0, (address, result.stderr))
        bad = self.run_command("inbox", "../../escape")
        self.assertEqual(bad.returncode, 2)
        missing = self.run_command("inbox", "unknown@node-a.helm")
        self.assertEqual(missing.returncode, 2)
        traversal = self.run_command("read", self.address, "../message")
        self.assertEqual(traversal.returncode, 2)

    def test_bbs_alert_schema_enum_and_required_expiry(self) -> None:
        posted = self.post_alert("pain", "Transport failed", scope="squadron:forge")
        self.assertEqual(posted.returncode, 0, posted.stderr)
        files = list((self.root / ".bbs/alerts").glob("*.json"))
        self.assertEqual(len(files), 1)
        alert = json.loads(files[0].read_text())
        self.assertEqual(alert, {
            "body": "fixture body",
            "expires_at": "2999-01-01T00:00:00Z",
            "id": posted.stdout.strip(),
            "issued_at": alert["issued_at"],
            "issued_by": "coordinator",
            "level": "pain",
            "schema": "mailcortex.bbs-alert.v1",
            "scope": {"kind": "squadron", "name": "forge"},
            "title": "Transport failed",
        })
        invalid = self.post_alert("emergency", "Unknown level")
        self.assertEqual(invalid.returncode, 2)
        missing_expiry = self.run_command(
            "bbs", "alert", "post", "--issued-by", "coordinator",
            "--level", "notice", "--title", "Missing", "--body", "expiry",
        )
        self.assertEqual(missing_expiry.returncode, 2)
        self.assertEqual(len(list((self.root / ".bbs/alerts").glob("*.json"))), 1)

    def test_bbs_alert_unauthorised_posts_are_refused(self) -> None:
        for seat in ("outsider", "unknown"):
            with self.subTest(seat=seat):
                result = self.post_alert("notice", "Refused", issued_by=seat)
                self.assertEqual(result.returncode, 2)
                self.assertIn("not authorised", result.stderr)
        self.assertFalse((self.root / ".bbs/alerts").exists())

    def test_bbs_alert_current_orders_levels_and_omits_expired(self) -> None:
        for level in ("calm", "notice", "pain", "adrenaline"):
            result = self.post_alert(level, level.title())
            self.assertEqual(result.returncode, 0, result.stderr)
        self.write_alert_fixture(level="pain", title="Old pain")
        current = self.run_command("bbs", "alert", "current", "--json")
        self.assertEqual(current.returncode, 0, current.stderr)
        alerts = json.loads(current.stdout)
        self.assertEqual([item["level"] for item in alerts],
                         ["pain", "adrenaline", "notice", "calm"])
        compact = self.run_command("bbs", "alert", "current")
        self.assertEqual(compact.returncode, 0, compact.stderr)
        self.assertEqual(len(compact.stdout.splitlines()), 4)
        self.assertNotIn("Old pain", compact.stdout)

    def test_bbs_alert_supersession_is_computed_without_mutation(self) -> None:
        original = self.post_alert("notice", "First state")
        self.assertEqual(original.returncode, 0, original.stderr)
        original_id = original.stdout.strip()
        original_path = self.root / ".bbs/alerts" / f"{original_id}.json"
        original_bytes = original_path.read_bytes()
        replacement = self.post_alert(
            "calm", "All clear", body="recovered", supersedes=original_id
        )
        self.assertEqual(replacement.returncode, 0, replacement.stderr)
        current = json.loads(self.run_command("bbs", "alert", "current", "--json").stdout)
        self.assertEqual([item["title"] for item in current], ["All clear"])
        self.assertEqual(original_path.read_bytes(), original_bytes)
        listed = json.loads(self.run_command("bbs", "alert", "list", "--json").stdout)
        self.assertEqual(len(listed), 2)

        future = self.write_alert_fixture(
            title="Future state", issued_at="2998-01-01T00:00:00Z",
            expires_at="2999-01-01T00:00:00Z",
        )
        refused = self.post_alert(
            "calm", "Impossible all clear", supersedes=str(future["id"])
        )
        self.assertEqual(refused.returncode, 2)
        self.assertIn("later record", refused.stderr)
        self.assertEqual(len(list((self.root / ".bbs/alerts").glob("*.json"))), 3)

    def test_reset_emitter_refuses_untrustworthy_signal_without_posting(self) -> None:
        result = self.run_command(
            "bbs", "alert", "emit-reset", "--issued-by", "quota-monitor"
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("trustworthy Codex quota signal unavailable", result.stderr)
        self.assertFalse((self.root / ".bbs/alerts").exists())

        self.usage_cache.write_text(json.dumps({
            "ts": 1,
            "result": {"provider": "codex", "state": "ok", "raw": {}},
        }))
        result = self.run_command(
            "bbs", "alert", "emit-reset", "--issued-by", "quota-monitor"
        )
        self.assertEqual(result.returncode, 2)
        self.assertFalse((self.root / ".bbs/alerts").exists())

    def test_reset_emitter_posts_once_from_fresh_absolute_quota_signal(self) -> None:
        observed = datetime.now(timezone.utc).replace(microsecond=0)
        reset = observed + timedelta(minutes=45)
        self.usage_cache.write_text(json.dumps({
            "ts": observed.timestamp(),
            "result": {
                "provider": "codex", "state": "ok", "source": "codex-native",
                "raw": {"provider": "codex", "source": "codex-native",
                        "usage": {"primary": {
                    "usedPercent": 35, "resetsAt": reset.isoformat(),
                }}},
            },
            "backoff_until": 0,
            "backoff_step": 0,
        }))
        args = ("bbs", "alert", "emit-reset", "--issued-by", "quota-monitor")
        first = self.run_command(*args)
        second = self.run_command(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        files = list((self.root / ".bbs/alerts").glob("*.json"))
        self.assertEqual(len(files), 1)
        alert = json.loads(files[0].read_text())
        self.assertEqual(alert["level"], "adrenaline")
        self.assertEqual(alert["expires_at"], reset.isoformat().replace("+00:00", "Z"))
        self.assertIn("65% remains", alert["body"])


class TangleVerifyTests(unittest.TestCase):
    """The drift check must fail loudly on every way a product can stop matching.

    Two real incidents motivated it: a regression test edited only in the emitted file and
    silently dropped by the next tangle, and a per-seat deadline that lived in the binary
    but never in the source. A verifier that passes when it cannot read a file, or that
    cannot notice a product the source no longer emits, would have missed both.
    """

    # Written by concatenation: a literal block marker inside this org would close the
    # enclosing source block and truncate the fixture that holds this very test.
    MARK = "#+"
    ORG = (MARK + "TITLE: fixture\n\n"
           + MARK + "BEGIN_SRC sh :tangle out/module.sh\n"
           "printf one\n"
           + MARK + "END_SRC\n")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.repo = Path(self.temporary.name)
        (self.repo / "fixture.org").write_text(self.ORG)
        (self.repo / "out").mkdir()
        (self.repo / "out/module.sh").write_text("printf one\n")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def verify(self) -> subprocess.CompletedProcess[str]:
        # Hermetic: the verifier must find its tangle wrapper itself, not inherit one from
        # the developer's PATH, or this test passes only on a machine that is already set up.
        env = {k: v for k, v in os.environ.items()
               if k not in {"TANGLE_ONE"} and k != "PATH"}
        env["PATH"] = "/usr/bin:/bin"
        return subprocess.run(
            [str(ROOT / "all/.local/bin/tangle-verify"), "--repo", str(self.repo), "--quiet"],
            text=True, capture_output=True, timeout=300, env=env)

    def test_clean_tree_passes(self) -> None:
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("DRIFT", result.stdout)

    def test_a_hand_edited_product_is_drift(self) -> None:
        (self.repo / "out/module.sh").write_text("printf two\n")
        result = self.verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DRIFT", result.stdout)

    def test_a_missing_product_is_drift(self) -> None:
        (self.repo / "out/module.sh").unlink()
        result = self.verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("absent from the tree", result.stdout)

    def test_a_product_the_source_no_longer_emits_is_an_orphan(self) -> None:
        self.assertEqual(self.verify().returncode, 0)
        (self.repo / "fixture.org").write_text("no blocks here\n")
        result = self.verify()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ORPHAN", result.stdout)

    def test_an_unreadable_product_is_drift_not_a_pass(self) -> None:
        (self.repo / "out/module.sh").chmod(0o000)
        try:
            result = self.verify()
        finally:
            (self.repo / "out/module.sh").chmod(0o600)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("UNREADABLE", result.stdout)

    def test_a_tangling_failure_is_its_own_exit_code(self) -> None:
        # An org the verifier cannot read must be a tangling failure (exit 2), not a
        # length-zero "clean" run, and not a traceback.
        (self.repo / "fixture.org").chmod(0o000)
        try:
            result = self.verify()
        finally:
            (self.repo / "fixture.org").chmod(0o600)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)


class ClosureTests(unittest.TestCase):
    """The path a seat is told to use to close mail must exist and must close it.

    Documented from rev 3 and never implemented: receipt last fell through to the
    Message-ID matcher, so a seat following its own wake prompt could not close
    anything, its mail stayed in new/, and every scan re-offered it. These tests hold
    the short form, the terminal state policy uses for mail nobody handled, and the
    wake line that names the command.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.root = base / "Mail"
        self.maildir = self.root / "consorts/reader"
        for leaf in ("tmp", "new", "cur"):
            (self.maildir / leaf).mkdir(parents=True, exist_ok=True)
        # Receipts live in the host runtime root, not under the Mail root, so a fixture
        # that forgets this shares its ledger with the live host -- the first run closes
        # the mail, and every later run correctly refuses because it *is* closed.
        self.state = base / "state"
        self.env = os.environ | {"MAILCORTEX_ROOT": str(self.root),
                                 "MAILCORTEX_RUNTIME": str(self.state)}

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def command(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(COMMAND), *args], env=self.env, text=True,
                              capture_output=True, timeout=60)

    def deliver(self, identifier: str, when: str, *, age: float = 0.0) -> Path:
        path = self.maildir / "new" / f"1700000000.{abs(hash(identifier)) % 100000}.fixture"
        path.write_text(
            f"From: writer@node.helm\nTo: reader@node.helm\n"
            f"Message-ID: <{identifier}>\nDate: {when}\nSubject: fixture\n\nbody\n",
            encoding="utf-8")
        if age:
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
        return path

    def test_receipt_last_closes_the_newest_unhandled_and_moves_it_out_of_new(self) -> None:
        old = self.deliver("old@node.helm", "Mon, 30 Nov 2026 10:00:00 +1100", age=500)
        new = self.deliver("new@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100", age=10)
        result = self.command("receipt", "reader", "last", "handling_completed")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(next((self.state / "receipts/reader").glob("*.json")).read_text())
        self.assertEqual(receipt["handling_state"], "handling_completed")
        self.assertTrue(any(p.name.startswith(new.name) for p in (self.maildir / "cur").iterdir()))
        self.assertTrue(old.exists(), "only the newest unhandled mail may be closed")
        second = self.command("receipt", "reader", "last", "handling_completed")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(old.exists())

    def test_receipt_last_is_idempotent_once_the_mail_is_closed(self) -> None:
        # Closing a closed mail is not a fault: the wake tells every seat to close the
        # mail it just handled, and a seat that already did so must not be told it erred.
        self.deliver("only@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100")
        first = self.command("receipt", "reader", "last", "handling_completed")
        self.assertEqual(first.returncode, 0, first.stderr)
        second = self.command("receipt", "reader", "last", "handling_completed")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already closed", second.stdout)
        receipts = [json.loads(p.read_text()) for p in (self.state / "receipts/reader").glob("*.json")]
        self.assertEqual(len(receipts), 1)

    def test_receipt_last_closes_a_mail_that_read_already_opened(self) -> None:
        # The advertised path is read-then-close. `read` writes handling_completed and
        # moves the mail to cur/, so a matcher that only looked in new/ answered "nothing
        # to close" to the exact sequence the wake prescribes.
        self.deliver("opened@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100")
        opened = self.command("read", "reader@node.helm", "opened@node.helm")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        closed = self.command("receipt", "reader", "last", "handling_completed")
        self.assertEqual(closed.returncode, 0, closed.stderr)
        self.assertIn("already closed", closed.stdout)

    def test_terminal_receipt_adds_seen_flag_to_mail_already_in_cur(self):
        path = self.deliver("filed@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100")
        filed = self.maildir / "cur" / (path.name + ":2,F")
        path.rename(filed)
        result = self.command("receipt", "reader", "<filed@node.helm>", "handling_rejected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(filed.parent.iterdir()), [filed.with_name(path.name + ":2,FS")])

    def test_receipt_reports_a_failed_move_and_writes_no_receipt(self) -> None:
        self.deliver("stuck@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100")
        (self.maildir / "cur").chmod(0o500)
        try:
            failed = self.command("receipt", "reader", "last", "handling_completed")
        finally:
            (self.maildir / "cur").chmod(0o700)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("cannot move", failed.stderr + failed.stdout)
        self.assertEqual(list((self.state / "receipts/reader").glob("*.json")), [],
                         "a receipt must not be written when the mail did not move")
        self.assertEqual(len(list((self.maildir / "new").iterdir())), 1)

    def test_expire_leaves_an_active_wake_alone_and_counts_it(self) -> None:
        path = self.deliver("inflight@node.helm", "Mon, 10 Nov 2026 09:00:00 +1100")
        receipt = self.state / "receipts/reader"
        receipt.mkdir(parents=True, exist_ok=True)
        # The receipt file is named by the hash of the canonical id; a fixture that
        # guesses the name tests nothing.
        key = hashlib.sha256("inflight@node.helm".encode("utf-8")).hexdigest()
        (receipt / f"{key}.json").write_text(json.dumps({
            "schema": "mailcortex.receipt.v2", "seat": "reader",
            "message_id": "<inflight@node.helm>", "wake_state": "injected"}))
        applied = self.command("expire", "reader", "--before", "2026-12-01", "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("active wake", applied.stdout)
        self.assertTrue(path.exists(), "a delivery in flight is not abandoned mail")
        forced = self.command("expire", "reader", "--before", "2026-12-01", "--apply",
                              "--include-active")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertFalse(path.exists())

    def test_expire_counts_undated_mail_and_settles_only_with_the_flag(self) -> None:
        undated = self.maildir / "new" / "1700000000.42.fixture"
        undated.write_text("From: writer@node.helm\nTo: reader@node.helm\n"
                           "Message-ID: <undated@node.helm>\nSubject: no date\n\nbody\n")
        # Old on the filesystem, so the cutoff genuinely covers it.
        old = time.time() - 30 * 86400
        os.utime(undated, (old, old))
        dry = self.command("expire", "reader", "--before", "2026-12-01")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("undated", dry.stdout)
        self.assertIn("0 message(s) older than", dry.stdout)
        self.assertTrue(undated.exists())
        applied = self.command("expire", "reader", "--before", "2026-12-01", "--apply")
        self.assertTrue(undated.exists(), "undated mail needs an explicit flag")
        settled = self.command("expire", "reader", "--before", "2026-12-01", "--apply", "--undated")
        self.assertEqual(settled.returncode, 0, settled.stderr)
        self.assertFalse(undated.exists())

    def test_undated_mail_that_arrived_after_the_cutoff_is_never_settled(self) -> None:
        # The flag settles mail by file age, not by absence of a Date header: a message that
        # arrived a minute ago has no Date and must still survive --undated.
        undated = self.maildir / "new" / "1700000000.43.fixture"
        undated.write_text("From: writer@node.helm\nTo: reader@node.helm\n"
                           "Message-ID: <fresh@node.helm>\nSubject: no date\n\nbody\n")
        settled = self.command("expire", "reader", "--before", "2026-12-01", "--apply", "--undated")
        self.assertEqual(settled.returncode, 0, settled.stderr)
        self.assertIn("younger than the cutoff", settled.stdout)
        self.assertTrue(undated.exists(), "a message that just arrived is not abandoned mail")

    def test_receipt_by_file_name_is_filed_under_the_carried_message_id(self) -> None:
        # The watcher looks receipts up by the header id; a receipt keyed by the filename is
        # invisible to it and the mail is offered again.
        path = self.deliver("named@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100")
        result = self.command("receipt", "reader", path.name, "handling_completed")
        self.assertEqual(result.returncode, 0, result.stderr)
        key = hashlib.sha256("named@node.helm".encode("utf-8")).hexdigest()
        self.assertTrue((self.state / f"receipts/reader/{key}.json").exists())

    def test_expire_is_a_dry_run_until_applied_and_records_the_truth(self) -> None:
        old = self.deliver("aged@node.helm", "Mon, 10 Nov 2026 09:00:00 +1100")
        live = self.deliver("live@node.helm", "Tue, 01 Dec 2026 09:00:00 +1100")
        dry = self.command("expire", "reader", "--before", "2026-12-01")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("would be settled", dry.stdout)
        self.assertTrue(old.exists(), "a dry run must not move mail")
        applied = self.command("expire", "reader", "--before", "2026-12-01", "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(live.exists(), "mail inside the cutoff must be left alone")
        states = [json.loads(p.read_text())["handling_state"]
                  for p in (self.state / "receipts/reader").glob("*.json")]
        self.assertEqual(states, ["handling_expired"])

    def test_the_wake_names_the_command_that_closes_the_mail(self) -> None:
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader(
            "seat_watcher", str(ROOT / "all/.local/bin/mailcortex-seat-watcher"))
        spec = importlib.util.spec_from_loader("seat_watcher", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        path = self.deliver("wake@node.helm", "Tue, 01 Dec 2026 10:00:00 +1100")
        prompt = module.wake_prompt({"transport": "opencode", "mailbox": "consorts/reader"}, path)
        self.assertIn("mailcortex receipt reader '<wake@node.helm>' handling_completed", prompt)


if __name__ == "__main__":
    unittest.main()
