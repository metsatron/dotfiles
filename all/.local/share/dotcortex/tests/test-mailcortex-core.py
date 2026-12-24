#!/usr/bin/env python3
"""Threading and opt-in Message-ID output fixtures for mailcortex."""

import shutil
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


MAILCORTEX = os.environ.get("MAILCORTEX", "/home/metsatron/DotCortex/all/.local/bin/mailcortex")
OWNER = "owner@test.helm"
FACE = "seat+xmpp-bridge@test.helm"


class MailCortexCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = dict(os.environ,
                        MAILCORTEX_ROOT=str(self.tmp / "Mail"),
                        MAILCORTEX_RUNTIME=str(self.tmp / "state"))
        self.mc(["provision", OWNER, FACE])

    def mc(self, args, check=True):
        return subprocess.run([MAILCORTEX, *args], env=self.env, text=True,
                              capture_output=True, check=check)

    def test_default_output_and_thread_headers(self):
        first = self.mc(["send", "--from", OWNER, "--to", FACE,
                         "--subject", "first", "--body", "hello"])
        self.assertNotIn("\t", first.stdout)
        second = self.mc(["send", "--from", OWNER, "--to", FACE,
                          "--subject", "second", "--body", "reply",
                          "--in-reply-to", "<first@example.test>", "--print-id"])
        filename, message_id = second.stdout.strip().split("\t")
        self.assertRegex(message_id, r"^<[^<>\s@]+@[^<>\s@]+>$")
        rendered = self.mc(["read", FACE, filename]).stdout
        self.assertIn("In-Reply-To: <first@example.test>", rendered)
        self.assertIn("References: <first@example.test>", rendered)

    def test_reply_expected_header_roundtrip(self):
        sent = self.mc(["s" + "end", "--from", OWNER, "--to", FACE,
                        "--subject", "question", "--body", "please answer",
                        "--reply-expected", "--recipient-local-only", "--print-id"])
        filename, _message_id = sent.stdout.strip().split("\t")
        rendered = self.mc(["read", FACE, filename]).stdout
        self.assertIn("X-MailCortex-Reply-Expected: yes", rendered)

    def test_malformed_parent_is_rejected(self):
        result = self.mc(["send", "--from", OWNER, "--to", FACE,
                          "--subject", "bad", "--body", "no",
                          "--in-reply-to", "not-a-message-id"], check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid Message-ID", result.stderr)

    def test_permission_auth_header_roundtrip_and_validation(self):
        auth = ("seat=fable;request_id=abcde;behavior=allow;timestamp=123;"
                + "hmac=" + "a" * 64)
        sent = self.mc(["send", "--from", OWNER, "--to", FACE,
                        "--subject", "permission", "--body", "decision",
                        "--permission-auth", auth, "--print-id"])
        filename, _message_id = sent.stdout.strip().split("\t")
        rendered = self.mc(["read", FACE, filename]).stdout
        self.assertIn("X-MailCortex-Permission: " + auth, rendered)
        invalid = self.mc(["send", "--from", OWNER, "--to", FACE,
                           "--subject", "bad", "--body", "no",
                           "--permission-auth", "forged"], check=False)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("invalid permission authentication", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
