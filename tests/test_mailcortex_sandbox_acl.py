import importlib.machinery
import importlib.util
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WT = Path(__file__).resolve().parents[1]
MAILCORTEX_BIN = WT / "all" / ".local" / "bin" / "mailcortex"


def _load_mailcortex():
    loader = importlib.machinery.SourceFileLoader("mailcortex_mod", str(MAILCORTEX_BIN))
    spec = importlib.util.spec_from_loader("mailcortex_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


MC = _load_mailcortex()


class TestMailCortexSandboxACL(unittest.TestCase):
    def test_setfacl_failure_with_existing_acl_falls_back_to_0640_mask(self):
        """Fails without the fix: when has_acl=True and setfacl fails (e.g. unmapped group:cortex
        in Codex userns), grant_mailbox_read falls back to chmod 0640 (mask r--, other ---)."""
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            mb = Path(tmp)
            f = mb / "msg.tmp"
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            with mock.patch.object(os, "getxattr", return_value=b"fake-acl"), \
                 mock.patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["setfacl"])):
                MC.grant_mailbox_read(f, mb, shared=False)
            mode = stat.S_IMODE(f.stat().st_mode)
            self.assertEqual(mode, 0o640)
            self.assertEqual(mode & 0o007, 0)  # other:: stays ---

    def test_setfacl_failure_with_different_owner_still_raises(self):
        """When owner != writer, chmod 0640 cannot add u:<owner>:r--, so it must still fail."""
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            mb = Path(tmp)
            f = mb / "msg.tmp"
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            fake_stat = os.stat_result((0o100600, 0, 0, 1, 99999, 99999, 0, 0, 0, 0))
            orig_stat = Path.stat

            def patched_stat(self_p, *a, **kw):
                if self_p == mb:
                    return fake_stat
                return orig_stat(self_p, *a, **kw)

            with mock.patch.object(Path, "stat", patched_stat), \
                 mock.patch.object(os, "getxattr", return_value=b"fake-acl"), \
                 mock.patch.object(subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["setfacl"])):
                with self.assertRaises(MC.MailCortexError):
                    MC.grant_mailbox_read(f, mb, shared=False)

    @unittest.skipUnless(
        shutil.which("codex") and shutil.which("setfacl") and shutil.which("getfacl"),
        "requires codex, setfacl, getfacl on Kikin",
    )
    def test_real_codex_sandbox_inherited_cortex_acl(self):
        """Reproduce inside `codex sandbox -P helmastra-coordinator` with real inherited group:cortex ACL."""
        d = Path(tempfile.mkdtemp(prefix="mc-sandbox-acl-", dir="/tmp"))
        try:
            subprocess.run(["setfacl", "-d", "-m", "g:cortex:r--,g::---,o::---", str(d)], check=True)
            script = (
                "import importlib.machinery, importlib.util, os\n"
                "from pathlib import Path\n"
                f"loader = importlib.machinery.SourceFileLoader('mc', {str(MAILCORTEX_BIN)!r})\n"
                "spec = importlib.util.spec_from_loader('mc', loader)\n"
                "mc = importlib.util.module_from_spec(spec)\n"
                "loader.exec_module(mc)\n"
                f"d = Path({str(d)!r})\n"
                "f = d / 'msg.tmp'\n"
                "fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
                "os.close(fd)\n"
                "mc.grant_mailbox_read(f, d, shared=False)\n"
            )
            r = subprocess.run(
                ["codex", "sandbox", "-P", "helmastra-coordinator", "--", "python3", "-c", script],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            acl = subprocess.check_output(["getfacl", "-p", str(d / "msg.tmp")], text=True)
            self.assertIn("group::---", acl)
            self.assertIn("other::---", acl)
            self.assertIn("mask::r--", acl)
            self.assertIn("group:cortex:r--", acl)
            self.assertNotIn("#effective:---", acl)
        finally:
            shutil.rmtree(d, ignore_errors=True)
