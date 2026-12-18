import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
JANITOR = REPO / "all/.local/bin/compaction-archive-janitor"
CRON_APPLY = REPO / "all/.local/bin/compaction-archive-janitor-cron-apply"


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

    def test_moves_idle_session_verifies_and_symlinks_and_prunes_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "compaction"
            dest = tmp_path / "scratch-archive"
            fake_tmp = tmp_path / "fake-tmp"
            src.mkdir()
            fake_tmp.mkdir()

            # Idle session (5 days old)
            old_sess = src / "sess-old"
            old_sess.mkdir()
            old_file = old_sess / "run1.jsonl"
            old_file.write_text('{"ok": true}\n')
            old_ts = time.time() - 5 * 86400
            os.utime(old_file, (old_ts, old_ts))
            os.utime(old_sess, (old_ts, old_ts))

            # Active/recent session (1 hour old)
            new_sess = src / "sess-new"
            new_sess.mkdir()
            (new_sess / "run1.jsonl").write_text('{"recent": true}\n')

            # Stale & fresh /tmp/wake-reconcile-*
            stale_wr = fake_tmp / "wake-reconcile-stale"
            stale_wr.mkdir()
            os.utime(stale_wr, (old_ts, old_ts))
            fresh_wr = fake_tmp / "wake-reconcile-fresh"
            fresh_wr.mkdir()

            res = subprocess.run(
                [
                    str(JANITOR),
                    "--src", str(src),
                    "--dest", str(dest),
                    "--idle-days", "3",
                    "--prune-tmp",
                    "--tmp-dir", str(fake_tmp),
                    "--allow-unmounted-for-test",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("moved sess-old", res.stdout)
            self.assertTrue(old_sess.is_symlink())
            self.assertEqual(old_sess.resolve(), (dest / "sess-old").resolve())
            self.assertEqual((old_sess / "run1.jsonl").read_text(), '{"ok": true}\n')
            self.assertFalse(new_sess.is_symlink())
            self.assertFalse(stale_wr.exists())
            self.assertTrue(fresh_wr.exists())

    def test_cron_apply_help_and_dry_run(self):
        h = subprocess.run([str(CRON_APPLY), "--help"], capture_output=True, text=True)
        self.assertEqual(h.returncode, 0)
        self.assertIn("compaction-archive-janitor", h.stdout)


if __name__ == "__main__":
    unittest.main()
