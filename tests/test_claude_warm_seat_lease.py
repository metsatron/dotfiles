import fcntl
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WT = Path(__file__).resolve().parents[1]
CLAUDE_WARM = WT / "all" / ".local" / "bin" / "claude-warm"
ORG_FILE = WT / "agents-claude-idle-supervisor.org"


def _load_claude_warm():
    loader = importlib.machinery.SourceFileLoader("claude_warm_mod", str(CLAUDE_WARM))
    spec = importlib.util.spec_from_loader("claude_warm_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


CW = _load_claude_warm()


class TestClaudeWarmSeatLease(unittest.TestCase):
    def _enroll_profile(self, root: Path, name: str, org_uuid: str) -> Path:
        p = root / name
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(p, 0o700)
        (p / ".ready").write_text("")
        (p / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": org_uuid}}))
        return p

    def test_two_seat_isolation_and_separate_quota_identity(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True)
            os.chmod(root, 0o700)
            self._enroll_profile(root, "gillean", "org-gillean-111")
            self._enroll_profile(root, "backup", "org-backup-222")
            (root / "seats").mkdir(mode=0o700)
            (root / "seats" / "auryn").mkdir(mode=0o700, parents=True)
            (root / "seats" / "fable").mkdir(mode=0o700, parents=True)
            (root / "seats" / "auryn" / ".active").write_text("gillean")
            (root / "seats" / "fable" / ".active").write_text("backup")

            clean_env = {"HOME": str(home), "CLAUDE_WARM_SEAT": "auryn"}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                lock_a = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "gillean")
                    hash_a = os.environ["CLAUDE_WARM_PRESERVATION_ACCOUNT_HASH"]
                finally:
                    lock_a.close()

            clean_env2 = {"HOME": str(home), "CLAUDE_WARM_SEAT": "fable"}
            with mock.patch.dict(os.environ, clean_env2, clear=True):
                lock_b = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "backup")
                    hash_b = os.environ["CLAUDE_WARM_PRESERVATION_ACCOUNT_HASH"]
                finally:
                    lock_b.close()

            self.assertNotEqual(hash_a, hash_b)

    def test_concurrent_per_seat_lock_isolation(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True)
            os.chmod(root, 0o700)
            self._enroll_profile(root, "gillean", "org-gillean-111")
            (root / "seats").mkdir(mode=0o700)
            (root / "seats" / "auryn").mkdir(mode=0o700, parents=True)
            (root / "seats" / "fable").mkdir(mode=0o700, parents=True)
            (root / "seats" / "auryn" / ".active").write_text("gillean")
            (root / "seats" / "fable" / ".active").write_text("default")

            # Exclusive lock held on auryn blocks auryn, NOT fable
            ex_lock = open(root / "seats" / "auryn" / ".lock", "w+")
            fcntl.flock(ex_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_WARM_SEAT": "auryn"}, clear=True):
                    with self.assertRaises(RuntimeError):
                        CW.bind_claude_profile()
                with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_WARM_SEAT": "fable"}, clear=True):
                    lock_f = CW.bind_claude_profile()
                    self.assertIsNotNone(lock_f)
                    lock_f.close()
            finally:
                ex_lock.close()

    def test_legacy_host_wide_fallback_preserved(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            home = Path(tmp)
            root = home / ".local/state/helmcortex/claude-accounts"
            root.mkdir(mode=0o700, parents=True)
            os.chmod(root, 0o700)
            self._enroll_profile(root, "gillean", "org-gillean-111")
            (root / ".active").write_text("gillean")

            # No seat env var -> uses legacy host-wide .active & .lock
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                lock = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "gillean")
                    self.assertTrue((root / ".lock").exists())
                finally:
                    lock.close()

            # Seat env var with no per-seat .active -> falls back to host-wide .active
            with mock.patch.dict(os.environ, {"HOME": str(home), "CLAUDE_WARM_SEAT": "auryn"}, clear=True):
                lock2 = CW.bind_claude_profile()
                try:
                    self.assertEqual(os.environ["CLAUDE_WARM_CLAUDE_PROFILE"], "gillean")
                finally:
                    lock2.close()

    def test_org_to_tangle_parity(self):
        org_text = ORG_FILE.read_text()
        tangled_text = CLAUDE_WARM.read_text()
        self.assertEqual(org_text.split("def claude_seat_name(", 1)[1].split("#+END_SRC", 1)[0].strip(),
                         tangled_text.split("def claude_seat_name(", 1)[1].strip())

    def test_launcher_labels(self):
        for label, seat in (("Opus", "claudeificus"), ("Auryn", "auryn"),
                            ("honey-opus-bot", "bunta"), ("Haiku", "haiku")):
            self.assertEqual(CW.claude_seat_name({"CLAUDE_WARM_HERDR_AGENT": label}), seat)
