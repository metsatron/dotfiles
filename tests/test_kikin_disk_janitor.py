import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
JANITOR = REPO / "all/.local/bin/compaction-archive-janitor"
CRON_APPLY = REPO / "all/.local/bin/compaction-archive-janitor-cron-apply"


def _load_janitor():
    loader = importlib.machinery.SourceFileLoader("compaction_archive_janitor_mod", str(JANITOR))
    spec = importlib.util.spec_from_loader("compaction_archive_janitor_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["compaction_archive_janitor_mod"] = mod
    loader.exec_module(mod)
    return mod


class CompactionArchiveJanitorTests(unittest.TestCase):
    def test_refuses_unmounted_scratch(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = subprocess.run(
                [str(JANITOR), "--mount-check", tmp],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("REFUSED", res.stderr)

    def test_moves_idle_session_verifies_and_symlinks_second_run_noop_and_prunes_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "compaction"
            dest = tmp_path / "scratch-archive"
            fake_tmp = tmp_path / "fake-tmp"
            src.mkdir()
            fake_tmp.mkdir()

            old_ts = time.time() - 5 * 86400
            # Idle session with a read-only file inside
            old_sess = src / "sess-old"
            old_sess.mkdir()
            old_file = old_sess / "run1.jsonl"
            old_file.write_text('{"ok": true}\n')
            old_file.chmod(0o444)
            os.utime(old_file, (old_ts, old_ts))
            os.utime(old_sess, (old_ts, old_ts))

            # Recent session untouched
            new_sess = src / "sess-new"
            new_sess.mkdir()
            (new_sess / "run1.jsonl").write_text('{"recent": true}\n')

            # Stale & fresh /tmp/wake-reconcile-*
            stale_wr = fake_tmp / "wake-reconcile-stale"
            stale_wr.mkdir()
            os.utime(stale_wr, (old_ts, old_ts))
            fresh_wr = fake_tmp / "wake-reconcile-fresh"
            fresh_wr.mkdir()

            cmd = [
                str(JANITOR),
                "--src", str(src),
                "--dest", str(dest),
                "--idle-days", "3",
                "--prune-tmp",
                "--tmp-dir", str(fake_tmp),
                "--allow-unmounted-for-test",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("moved sess-old", res.stdout)
            self.assertTrue(old_sess.is_symlink())
            self.assertEqual(old_sess.resolve(), (dest / "sess-old").resolve())
            self.assertEqual((old_sess / "run1.jsonl").read_text(), '{"ok": true}\n')
            self.assertFalse(new_sess.is_symlink())
            self.assertFalse(stale_wr.exists())
            self.assertTrue(fresh_wr.exists())

            # Second run over already-moved session is a no-op
            res2 = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
            self.assertEqual(res2.stdout.strip(), "")

    def test_open_file_in_session_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "compaction"
            dest = tmp_path / "scratch-archive"
            src.mkdir()
            old_ts = time.time() - 5 * 86400
            open_sess = src / "sess-open"
            open_sess.mkdir()
            f = open_sess / "active.jsonl"
            f.write_text("open\n")
            os.utime(f, (old_ts, old_ts))
            os.utime(open_sess, (old_ts, old_ts))

            with f.open("r"):
                res = subprocess.run(
                    [str(JANITOR), "--src", str(src), "--dest", str(dest), "--allow-unmounted-for-test"],
                    capture_output=True,
                    text=True,
                )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("skip open sess-open", res.stdout)
            self.assertFalse(open_sess.is_symlink())

    def test_dangling_symlink_does_not_abort_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "compaction"
            dest = tmp_path / "scratch-archive"
            src.mkdir()
            old_ts = time.time() - 5 * 86400

            s1 = src / "sess-dangling"
            s1.mkdir()
            (s1 / "broken").symlink_to("/nonexistent/target")
            os.utime(s1 / "broken", (old_ts, old_ts), follow_symlinks=False)
            os.utime(s1, (old_ts, old_ts))

            s2 = src / "sess-good"
            s2.mkdir()
            g = s2 / "ok.txt"
            g.write_text("hello\n")
            os.utime(g, (old_ts, old_ts))
            os.utime(s2, (old_ts, old_ts))

            res = subprocess.run(
                [str(JANITOR), "--src", str(src), "--dest", str(dest), "--allow-unmounted-for-test"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue(s1.is_symlink())
            self.assertTrue(s2.is_symlink())
            self.assertEqual(os.readlink(dest / "sess-dangling" / "broken"), "/nonexistent/target")

    def test_verify_mismatch_keeps_source_and_rmtree_failure_reported(self):
        mod = _load_janitor()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "compaction"
            dest = tmp_path / "scratch-archive"
            src.mkdir()
            old_ts = time.time() - 5 * 86400

            s1 = src / "sess-mismatch"
            s1.mkdir()
            (s1 / "a.txt").write_text("data\n")
            os.utime(s1 / "a.txt", (old_ts, old_ts))
            os.utime(s1, (old_ts, old_ts))

            with mock.patch.object(mod, "_tree_manifest", side_effect=[{"a.txt": "1"}, {"a.txt": "2"}]):
                ok, msg = mod.move_session(s1, dest)
            self.assertFalse(ok)
            self.assertIn("error verify-mismatch", msg)
            self.assertFalse(s1.is_symlink())
            self.assertTrue((s1 / "a.txt").exists())

            # rmtree failure reported and stale staging warned on next run
            s2 = src / "sess-rmtree-fail"
            s2.mkdir()
            (s2 / "b.txt").write_text("data\n")
            os.utime(s2 / "b.txt", (old_ts, old_ts))
            os.utime(s2, (old_ts, old_ts))

            with mock.patch.object(mod, "_rmtree_with_chmod", side_effect=PermissionError("locked")):
                ok2, msg2 = mod.move_session(s2, dest)
            self.assertFalse(ok2)
            self.assertIn("error cleanup-staging", msg2)

            res = subprocess.run(
                [str(JANITOR), "--src", str(src), "--dest", str(dest), "--allow-unmounted-for-test"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("warn stale-staging", res.stdout)

    def test_no_space_refused(self):
        mod = _load_janitor()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "compaction"
            dest = tmp_path / "scratch-archive"
            src.mkdir()
            s = src / "sess-nospace"
            s.mkdir()
            (s / "a.txt").write_text("x" * 100)
            ok, msg = mod.move_session(s, dest, min_free_margin_bytes=10**18)
            self.assertFalse(ok)
            self.assertIn("error no-space", msg)
            self.assertFalse(s.is_symlink())

    def test_cron_apply_help_and_dry_run(self):
        h = subprocess.run([str(CRON_APPLY), "--help"], capture_output=True, text=True)
        self.assertEqual(h.returncode, 0)
        self.assertIn("compaction-archive-janitor", h.stdout)


if __name__ == "__main__":
    unittest.main()
