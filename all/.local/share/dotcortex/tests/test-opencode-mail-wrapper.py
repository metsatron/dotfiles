#!/usr/bin/env python3
"""Tests for opencode-mailcortex wrapper and mailcortex-cross-uid-provision."""

import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve()
REPO = HERE.parents[5]
WRAPPER = REPO / "all/.bots/templates/opencode-mailcortex"
PROVISIONER = REPO / "all/.local/bin/mailcortex-cross-uid-provision"
IMPL = REPO / "all/.local/bin/mailcortex"


class OpenCodeMailWrapperTests(unittest.TestCase):
    def setUp(self):
        # Local ext4 /tmp is required because POSIX setfacl is unsupported over NFS scratch mounts.
        self.temp = tempfile.TemporaryDirectory(dir="/tmp", prefix="opencode-mail-test-")
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_wrapper_has_shebang_and_does_not_hang_on_open_stdin(self):
        raw = WRAPPER.read_bytes()
        self.assertTrue(raw.startswith(b"#!/bin/sh\n"), "wrapper must start with #!/bin/sh")
        stub = self.base / "stub_mailcortex.py"
        stub.write_text(
            "import json, os, sys\n"
            "print(json.dumps({'argv': sys.argv[1:], 'root': os.environ['MAILCORTEX_ROOT'], "
            "'reg': os.environ['MAILCORTEX_SEAT_REGISTRY']}))\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [str(WRAPPER), "inbox", "ecco@kikin.helm"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "HOME": str(self.base), "MAILCORTEX_IMPL": str(stub)},
        )
        try:
            out, err = proc.communicate(timeout=3)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 0, err.decode())
        self.assertIn('"argv": ["inbox", "ecco@kikin.helm"]', out.decode())
        self.assertIn(f'"reg": "{self.base}/.config/mailcortex/agents-registry.json"', out.decode())

    def test_provision_apply_and_check_roundtrip(self):
        owner = pwd.getpwuid(os.geteuid()).pw_name
        mail_root = self.base / "Mail"
        consorts = mail_root / "consorts"
        gemma = consorts / "gemma"
        for sub in ("tmp", "new", "cur"):
            (gemma / sub).mkdir(parents=True)
            (gemma / sub).chmod(0o700)
        gemma.chmod(0o700)

        agent_home = self.base / "agent-opencode"
        (agent_home / ".local/bin").mkdir(parents=True)
        (agent_home / ".local/bin/mailcortex").write_text("/bin/sh\necho broken\n", encoding="utf-8")

        common = [
            sys.executable, str(PROVISIONER),
            "--mail-root", str(mail_root),
            "--agent-home", str(agent_home),
            "--agent-user", "",
            "--owner", owner,
            "--acl-user", owner,
            "--acl-group", "",
            "--seat", "gemma",
        ]

        pre_check = subprocess.run([*common, "--check"], capture_output=True, text=True)
        self.assertNotEqual(pre_check.returncode, 0)

        dry = subprocess.run(common, capture_output=True, text=True, check=True)
        self.assertIn("DRY-RUN", dry.stdout)
        self.assertTrue((agent_home / ".local/bin/mailcortex").read_text().startswith("/bin/sh\n"))

        applied = subprocess.run([*common, "--apply"], capture_output=True, text=True, check=True)
        self.assertIn("synced", applied.stdout)
        self.assertEqual((agent_home / ".local/bin/mailcortex").read_bytes(), WRAPPER.read_bytes())
        self.assertEqual((agent_home / ".local/lib/mailcortex.py").read_bytes(), IMPL.read_bytes())
        self.assertEqual(stat.S_IMODE((gemma / "tmp").stat().st_mode), 0o1770)
        self.assertEqual(stat.S_IMODE((gemma / "new").stat().st_mode), 0o1770)
        self.assertEqual(stat.S_IMODE((gemma / "cur").stat().st_mode), 0o700)

        post_check = subprocess.run([*common, "--check"], capture_output=True, text=True)
        self.assertEqual(post_check.returncode, 0, post_check.stderr)

    def test_provision_refuses_wrapper_missing_shebang(self):
        bad_tpl = self.base / "bad-wrapper"
        bad_tpl.write_text("/bin/sh\necho bad\n", encoding="utf-8")
        mail_root = self.base / "Mail"
        for sub in ("tmp", "new", "cur"):
            (mail_root / "consorts/gemma" / sub).mkdir(parents=True)
        agent_home = self.base / "agent"
        agent_home.mkdir()
        res = subprocess.run(
            [
                sys.executable, str(PROVISIONER),
                "--mail-root", str(mail_root),
                "--opencode-template", str(bad_tpl),
                "--agent-home", str(agent_home),
                "--agent-user", "",
                "--acl-group", "",
                "--check",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("missing #! shebang", res.stderr)


if __name__ == "__main__":
    unittest.main()
