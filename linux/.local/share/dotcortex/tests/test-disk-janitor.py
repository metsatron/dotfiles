#!/usr/bin/env python3
#!/usr/bin/env python3

from __future__ import annotations

import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[5]
CLEANER = ROOT / "linux/.local/bin/disk-janitor"
INSTALLER = ROOT / "linux/.local/bin/disk-janitor-cron-apply"

DAY = 86400
BELOW_THRESHOLD_AVAIL_KB = 10_000_000   # ~9.5 GiB free on / -> below the 15 GiB default
ABOVE_THRESHOLD_AVAIL_KB = 100_000_000  # ~95 GiB free on / -> above the threshold


def write_df(path: Path, avail_kb: int) -> None:
    path.write_text(
        "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
        "/dev/fixture 1000000000 500000000 %d 50%% /\n" % avail_kb,
        encoding="utf-8",
    )


class DiskJanitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        (self.home / ".npm" / "_npx").mkdir(parents=True)
        (self.home / ".cache").mkdir(parents=True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.npm_log = self.root / "npm.log"
        fake_npm = self.bin / "npm"
        fake_npm.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "' + str(self.npm_log) + '"\n'
            'rm -rf "$HOME/.npm/_cacache"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_npm.chmod(0o755)
        fake_guix = self.bin / "guix"
        fake_guix.write_text(
            "#!/bin/sh\n"
            'printf "/gnu/store/dead-a\\n/gnu/store/dead-b\\n"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_guix.chmod(0o755)
        self.df = self.root / "df.txt"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def env(self, avail_kb: int = BELOW_THRESHOLD_AVAIL_KB) -> dict[str, str]:
        write_df(self.df, avail_kb)
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(self.home),
                "PATH": "%s:%s" % (self.bin, os.environ["PATH"]),
                "DISK_JANITOR_ROOT_DF_FILE": str(self.df),
                "DISK_JANITOR_GUIX_BIN": str(self.bin / "guix"),
                # the live host's own npm/npx processes must not leak into these tests
                "DISK_JANITOR_PGREP": "false",
            }
        )
        return env

    def run_cleaner(self, *args: str, avail_kb: int = BELOW_THRESHOLD_AVAIL_KB) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(CLEANER), *args], env=self.env(avail_kb), text=True, capture_output=True
        )

    def make_entry(self, base: Path, name: str, age_days: int, size: int) -> Path:
        entry = base / name
        entry.mkdir(parents=True, exist_ok=True)
        (entry / "data.bin").write_bytes(b"x" * size)
        stamp = int(time.time()) - age_days * DAY
        # age is the newest mtime anywhere inside, so date the contents as well as the dir
        os.utime(entry / "data.bin", (stamp, stamp))
        os.utime(entry, (stamp, stamp))
        return entry

    def populate(self) -> dict[str, Path]:
        npx = self.home / ".npm" / "_npx"
        cache = self.home / ".cache"
        cacache = self.home / ".npm" / "_cacache"
        cacache.mkdir(parents=True, exist_ok=True)
        (cacache / "index-v5").mkdir(parents=True, exist_ok=True)
        (cacache / "index-v5" / "entry").write_bytes(b"z" * 2048)
        outside = self.root / "outside"
        outside.mkdir(exist_ok=True)
        (outside / "keep.txt").write_bytes(b"keep")
        escape = cache / "escape-link"
        escape.symlink_to(outside)
        stamp = int(time.time()) - 40 * DAY
        os.utime(escape, (stamp, stamp), follow_symlinks=False)
        return {
            "npx_old": self.make_entry(npx, "old-npx", 10, 1024),
            "npx_young": self.make_entry(npx, "young-npx", 1, 512),
            "cache_old": self.make_entry(cache, "old-cache", 40, 4096),
            "cache_allowlisted": self.make_entry(cache, "pip", 40, 8192),
            "cache_young": self.make_entry(cache, "young-cache", 5, 256),
            "cacache": cacache,
            "escape": escape,
            "outside": outside,
        }

    def all_fixture_paths(self, made: dict[str, Path]) -> list[Path]:
        return [
            made["npx_old"], made["npx_young"], made["cache_old"],
            made["cache_allowlisted"], made["cache_young"], made["cacache"],
            made["escape"], made["outside"], made["outside"] / "keep.txt",
        ]

    def test_report_changes_nothing(self) -> None:
        made = self.populate()
        for args in ((), ("--report",)):
            with self.subTest(args=args):
                result = self.run_cleaner(*args)
                self.assertEqual(result.returncode, 0, result.stderr)
                out = result.stdout
                for target in ("npm-cache", "npx-cache", "user-cache"):
                    self.assertIn("target %s:" % target, out)
                self.assertIn("would free", out)
                self.assertIn("guix-store: 2 dead paths", out)
                self.assertIn("flatpak-apps:", out)
                self.assertIn("refused", out)
                # the total must be the sum of the targets' "would free" figures (it printed 0 before)
                import re
                parts = [int(n) for n in re.findall(r"^target [a-z-]+: would free (\d+) bytes", out, re.M)]
                total = re.search(r"^total: would free (\d+) bytes across (\d+) candidate", out, re.M)
                self.assertIsNotNone(total, out)
                self.assertEqual(int(total.group(1)), sum(parts), out)
                self.assertGreater(int(total.group(2)), 0, out)
                self.assertIn("total: would free", out)
                self.assertIn("report only; nothing changed", out)
                for path in self.all_fixture_paths(made):
                    self.assertTrue(path.exists(), str(path))
                self.assertFalse(self.npm_log.exists())
                self.assertFalse((self.home / ".local").exists())

    def test_apply_below_threshold_cleans_eligible_entries(self) -> None:
        made = self.populate()
        result = self.run_cleaner("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in result.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, result.stdout)
        self.assertIn("apply complete", lines[0])
        self.assertIn("freed", lines[0])
        self.assertFalse(made["npx_old"].exists())
        self.assertFalse(made["cache_old"].exists())
        self.assertFalse(made["cacache"].exists())
        self.assertTrue(made["npx_young"].exists())
        self.assertTrue(made["cache_young"].exists())
        self.assertTrue(made["cache_allowlisted"].exists())
        self.assertTrue(made["escape"].exists())
        self.assertTrue((made["outside"] / "keep.txt").exists())
        self.assertIn("refused", result.stderr)
        self.assertEqual(self.npm_log.read_text().strip(), "cache clean --force")
        log_dir = self.home / ".local/state/disk-janitor"
        self.assertEqual(log_dir.stat().st_mode & 0o777, 0o700)
        log = log_dir / "actions.log"
        entries = [line for line in log.read_text().splitlines() if line.strip()]
        self.assertGreaterEqual(len(entries), 3)
        self.assertTrue(all("bytes=" in line and "target=" in line for line in entries))
        self.assertTrue(any("target=npm-cache" in line for line in entries))
        self.assertTrue(any("target=npx-cache" in line for line in entries))
        self.assertTrue(any("target=user-cache" in line for line in entries))
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_apply_above_threshold_does_nothing(self) -> None:
        made = self.populate()
        result = self.run_cleaner("--apply", avail_kb=ABOVE_THRESHOLD_AVAIL_KB)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to do", result.stdout)
        self.assertIn("threshold", result.stdout)
        for path in self.all_fixture_paths(made):
            self.assertTrue(path.exists(), str(path))
        self.assertFalse(self.npm_log.exists())
        self.assertFalse((self.home / ".local").exists())

    def test_an_old_dir_with_a_fresh_file_inside_is_kept(self) -> None:
        # Fable's review: ~/.cache/borg's top mtime was a month old while its chunk cache was fresh.
        cache = self.home / ".cache"
        live = self.make_entry(cache, "live-cache", 60, 512)
        (live / "fresh.bin").write_bytes(b"f")  # written now
        old = int(time.time()) - 60 * DAY
        os.utime(live, (old, old))
        result = self.run_cleaner("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(live.exists(), result.stdout + result.stderr)

    def test_borg_keyring_and_state_dirs_are_never_removed(self) -> None:
        cache = self.home / ".cache"
        borg = self.make_entry(cache, "borg", 90, 256)
        keyring = self.make_entry(cache, "keyring-AB12CD", 90, 64)
        state = self.make_entry(cache, "ductor-candidates", 90, 128)
        report = self.run_cleaner("--report").stdout
        self.assertIn("report only (looks like state; owner to decide): %s" % state, report)
        self.run_cleaner("--apply")
        for kept in (borg, keyring, state):
            self.assertTrue(kept.exists(), kept)

    def test_an_npx_entry_a_live_process_runs_from_is_kept(self) -> None:
        npx = self.home / ".npm" / "_npx"
        server = self.make_entry(npx, "mcp-server", 30, 256)
        proc = subprocess.Popen(["sleep", "60"], cwd=server)
        try:
            result = self.run_cleaner("--apply")
        finally:
            proc.kill()
            proc.wait()
        self.assertTrue(server.exists(), result.stdout + result.stderr)
        self.assertIn("in use by a live process", result.stderr)

    def test_npm_cache_is_skipped_while_npm_runs(self) -> None:
        made = self.populate()
        busy = self.root / "busybin"
        busy.mkdir()
        fake = busy / "pnpm"
        fake.write_text("#!/bin/sh\nsleep 60\n")
        fake.chmod(0o755)
        # an install-type verb is what blocks the clean (its argv reads "pnpm install")
        proc = subprocess.Popen(["/bin/sh", str(fake), "install"])
        try:
            env = self.env()
            env["DISK_JANITOR_PGREP"] = shutil.which("pgrep")
            result = subprocess.run([str(CLEANER), "--report"], env=env, text=True, capture_output=True)
        finally:
            proc.kill()
            proc.wait()
        self.assertIn("target npm-cache: skipped (an npm, npx or pnpm process", result.stdout)
        self.assertTrue(made["cacache"].exists())

    def test_symlink_escape_is_refused(self) -> None:
        cache = self.home / ".cache"
        outside = self.root / "elsewhere"
        outside.mkdir()
        precious = outside / "precious.txt"
        precious.write_bytes(b"p" * 100)
        link = cache / "escape"
        link.symlink_to(precious)
        stamp = int(time.time()) - 40 * DAY
        os.utime(link, (stamp, stamp), follow_symlinks=False)
        result = self.run_cleaner("--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(link.exists())
        self.assertTrue(precious.exists())
        self.assertIn("refused", result.stderr)

    def test_foreign_uid_entry_is_refused(self) -> None:
        cache = self.home / ".cache"
        foreign = self.make_entry(cache, "foreign-old", 40, 512)
        normal = self.make_entry(cache, "normal-old", 40, 512)
        driver = self.root / "driver.sh"
        driver.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "DISK_JANITOR_NO_MAIN=1\n"
            "source %s\n"
            "path_owned_by_current_uid() {\n"
            "  case \"$1\" in *foreign-old*) return 1 ;; esac\n"
            "  return 0\n"
            "}\n"
            "main --apply --min-free-gb 15\n" % CLEANER,
            encoding="utf-8",
        )
        driver.chmod(0o755)
        result = subprocess.run([str(driver)], env=self.env(), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(foreign.exists())
        self.assertFalse(normal.exists())

    def test_help_and_unknown_flag(self) -> None:
        for flag in ("-h", "--help"):
            result = self.run_cleaner(flag)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertFalse((self.home / ".local").exists())
        result = self.run_cleaner("--bogus")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Usage:", result.stderr)
        result = self.run_cleaner("--skip", "bogus-target")
        self.assertEqual(result.returncode, 2)
        result = self.run_cleaner("--min-free-gb", "abc")
        self.assertEqual(result.returncode, 2)

    def test_skip_target(self) -> None:
        made = self.populate()
        result = self.run_cleaner("--apply", "--skip", "npx-cache", "--skip", "user-cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(made["cacache"].exists())
        self.assertTrue(made["npx_old"].exists())
        self.assertTrue(made["cache_old"].exists())
        log = (self.home / ".local/state/disk-janitor/actions.log").read_text()
        self.assertIn("target=npm-cache", log)
        self.assertNotIn("target=npx-cache", log)
        self.assertNotIn("target=user-cache", log)
        result = self.run_cleaner("--report", "--skip", "npm-cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("target npm-cache: skipped", result.stdout)
        self.assertIn("target npx-cache:", result.stdout)
        self.assertTrue(made["npx_old"].exists())

    def test_log_rotation_at_1_mib_keeps_3(self) -> None:
        log_dir = self.home / ".local/state/disk-janitor"
        log_dir.mkdir(parents=True)
        log = log_dir / "actions.log"
        big = b"A" * (1024 * 1024 + 10)
        log.write_bytes(big)
        (log_dir / "actions.log.1").write_bytes(b"old-1")
        (log_dir / "actions.log.2").write_bytes(b"old-2")
        (log_dir / "actions.log.3").write_bytes(b"old-3")
        driver = self.root / "rotate-driver.sh"
        driver.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "DISK_JANITOR_NO_MAIN=1\n"
            "source %s\n"
            "rotate_log\n" % CLEANER,
            encoding="utf-8",
        )
        driver.chmod(0o755)
        env = self.env()
        result = subprocess.run([str(driver)], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(log.exists())
        self.assertEqual((log_dir / "actions.log.1").read_bytes(), big)
        self.assertEqual((log_dir / "actions.log.2").read_bytes(), b"old-1")
        self.assertEqual((log_dir / "actions.log.3").read_bytes(), b"old-2")
        self.assertFalse((log_dir / "actions.log.4").exists())
        log.write_bytes(b"small")
        result = subprocess.run([str(driver)], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_bytes(), b"small")
        self.assertEqual((log_dir / "actions.log.1").read_bytes(), big)

    def installer_env(self, target: Path) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "DISK_JANITOR_CRON_TARGET": str(target),
                "DISK_JANITOR_HOSTNAME": "kikin-kushi",
                "DISK_JANITOR_HOME": str(self.home),
                "DISK_JANITOR_USER": "test-user",
                "DISK_JANITOR_UID": "1234",
                "DISK_JANITOR_BIN": str(CLEANER),
            }
        )
        return env

    def expected_entry(self) -> str:
        cron_path = "%s/.guix-extra-profiles/core/core/bin:%s/.local/bin:/usr/local/bin:/usr/bin:/bin" % (
            self.home, self.home
        )
        state_dir = self.home / ".local/state/disk-janitor"
        return (
            "# HelmCortex disk-janitor; managed by disk-janitor-cron-apply.\n"
            "SHELL=/bin/sh\n"
            "PATH=%s\n"
            "40 4 * * * test-user umask 077; mkdir -p %s && HOME=%s PATH=%s %s --apply --min-free-gb 15 >>%s/cron.log 2>&1\n"
            % (cron_path, state_dir, self.home, cron_path, CLEANER, state_dir)
        )

    def test_installer_check_is_non_mutating(self) -> None:
        target = self.root / "cron-entry"
        target.write_text(self.expected_entry(), encoding="utf-8")
        before = target.read_bytes()
        result = subprocess.run(
            [str(INSTALLER), "--check"], env=self.installer_env(target), text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_bytes(), before)
        self.assertFalse((self.home / ".local").exists())
        target.write_text("drifted\n", encoding="utf-8")
        result = subprocess.run(
            [str(INSTALLER), "--check"], env=self.installer_env(target), text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("drift", result.stderr)

    def test_installer_dry_run_renders_0440_apply_entry(self) -> None:
        target = self.root / "cron-entry"
        result = subprocess.run(
            [str(INSTALLER), "--dry-run"], env=self.installer_env(target), text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, self.expected_entry())
        self.assertIn("40 4 * * *", result.stdout)
        self.assertIn("--apply", result.stdout)
        self.assertFalse(target.exists())

    def test_installer_refuses_other_hosts(self) -> None:
        target = self.root / "cron-entry"
        env = self.installer_env(target)
        env["DISK_JANITOR_HOSTNAME"] = "some-other-host"
        result = subprocess.run(
            [str(INSTALLER), "--dry-run"], env=env, text=True, capture_output=True
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing", result.stderr)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
