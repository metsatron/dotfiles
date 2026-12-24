#!/usr/bin/env python3
#!/usr/bin/env python3

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[5]
CLEANER = ROOT / "linux/.local/bin/disk-janitor"
INSTALLER = ROOT / "linux/.local/bin/disk-janitor-cron-apply"

DAY = 86400

# The janitor drives PromptGolf through two verbs. This keeps their contract against a
# temporary map; test-disk-janitor-promptgolf.py runs the same moves against the real one.
FAKE_PROMPT_GOLF = """#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
map_path = Path(os.environ["FAKE_PG_MAP"])
fail = os.environ.get("FAKE_PG_FAIL", "").split(",")
with open(os.environ["FAKE_PG_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")

def git(tree, *words):
    done = subprocess.run(["git", "-C", tree, *words], capture_output=True, text=True)
    if done.returncode:
        sys.exit(words[0] + ": " + done.stderr.strip())
    return done.stdout.strip()

def refuse(why):
    sys.exit(args[0] + ": " + why)

if "--help" in args:
    sys.exit("no such verb" if "no-record-move" in fail else 0)
if args[0] in fail:
    refuse("refused by the test")
if args[0] == "activity":
    courses = Path(os.environ["HELMCORTEX_ROOT"]) / "ROOTS/PromptGolf/courses"
    for hole in args[1:]:
        files = list(courses.glob("*/holes/*/" + hole + ".json"))
        if files:
            print(hole + "\\t" + str(int(max(f.stat().st_mtime for f in files))) + "\\tthe hole file written")
        else:
            print(hole + "\\tunknown\\tno hole of that name")
    sys.exit(0)
entries = json.loads(map_path.read_text())["entries"]
if args[0] == "adopt":
    course, hole, _, tree = args[1:5]
    holes = Path(os.environ["HELMCORTEX_ROOT"]) / "ROOTS/PromptGolf/courses" / course / "holes"
    if not any((holes / state / (hole + ".json")).is_file() for state in ("active", "queued")):
        refuse("refusing unknown hole")
    if any(e["hole"] == hole for e in entries):
        refuse("hole " + hole + " already has a live builder")
    branch = git(tree, "symbolic-ref", "--short", "HEAD")
    repo = Path(git(tree, "worktree", "list", "--porcelain").splitlines()[0].split(" ", 1)[1]).name
    entries.append({"repo": repo, "branch": branch, "hole": hole})
elif args[0] == "record-move":
    opts = dict(zip(args[1::2], args[2::2]))
    if "record-silently" in fail:
        sys.exit(0)
    now = opts["--to"]
    branch = git(now, "symbolic-ref", "--short", "HEAD")
    if "worktree " + now not in git(now, "worktree", "list", "--porcelain").splitlines():
        refuse("git does not record a worktree at " + now)
    found = [e for e in entries if e["branch"] == branch]
    if not found:
        refuse(branch + " is not bound to any hole: adopt it first")
    moves = found[0].setdefault("moves", [])
    moves.append({"from": opts["--from"], "to": now, "by": opts["--by"], "why": opts["--reason"], "at": "t"})
    listed = git(now, "worktree", "list", "--porcelain")
    if "locked promptgolf-moved from:" + moves[0]["from"] in listed.splitlines():
        git(now, "worktree", "unlock", now)
    if now != moves[0]["from"]:
        git(now, "worktree", "lock", "--reason", "promptgolf-moved from:" + moves[0]["from"], now)
else:
    refuse("unknown verb")
kill_at, _, nth = os.environ.get("FAKE_PG_KILL", "").partition(":")
calls = [c for c in Path(os.environ["FAKE_PG_LOG"]).read_text().splitlines()
         if c.startswith("record-move ") and "--help" not in c]
dies = args[0] == "record-move" and len(calls) == int(nth or 1)
if dies and kill_at == "before-write":
    os.kill(int(os.environ["JANITOR_PID"]), 9)
    sys.exit(1)
map_path.write_text(json.dumps({"entries": entries}))
if dies and kill_at == "after-write":
    os.kill(int(os.environ["JANITOR_PID"]), 9)
"""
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
        self._tmp = tempfile.TemporaryDirectory(prefix="disk-janitor-test-")
        # git records resolved paths: a temp folder reached through a link must not differ
        self.root = Path(self._tmp.name).resolve()
        self.builder_map = self.root / "worktree-map.json"
        self.write_builders()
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
        self.guix_log = self.root / "guix.log"
        fake_guix.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "' + str(self.root / "guix.log") + '"\n'
            'case "$1" in package|pull) exit 0 ;; esac\n'
            'printf "/gnu/store/dead-a\\n/gnu/store/dead-b\\n"\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_guix.chmod(0o755)
        self.podman_log = self.root / "podman.log"
        fake_podman = self.bin / "podman"
        fake_podman.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "' + str(self.podman_log) + '"\n'
            'case "$1" in images) printf "deadbeef\\n" ;; esac\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_podman.chmod(0o755)
        self.tmproot = self.root / "tmproot"
        self.tmproot.mkdir()
        self.offload = self.root / "offload"
        self.offload.mkdir()
        self.offload_wt = self.root / "offload-worktrees"
        self.offload_wt.mkdir()
        self.df = self.root / "df.txt"
        self.helm = self.root / "helm"
        self.golf = self.bin / "prompt-golf"
        self.golf.write_text(FAKE_PROMPT_GOLF, encoding="utf-8")
        self.golf.chmod(0o755)
        self.golf_log = self.root / "prompt-golf.log"
        # the janitor's own scratch files: a killed run cannot remove them, the fixture does
        (self.root / "scratch-tmp").mkdir()

    def tearDown(self) -> None:
        # read-only and unreadable fixtures would otherwise survive the cleanup
        for dirpath, dirnames, _ in os.walk(self.root):
            for name in dirnames:
                path = os.path.join(dirpath, name)
                if not os.path.islink(path):
                    os.chmod(path, 0o700)
        self._tmp.cleanup()

    def write_builders(self, *entries: tuple[str, str, str]) -> None:
        self.builder_map.write_text(json.dumps(
            {"entries": [{"repo": r, "branch": b, "hole": h} for r, b, h in entries]}), encoding="utf-8")
        for _, _, hole in entries:
            self.make_hole(hole)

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
                # the routine targets never see the real /tmp, worktrees, podman or scratch disk
                "DISK_JANITOR_TMP_ROOT": str(self.tmproot),
                "DISK_JANITOR_OFFLOAD_ROOT": str(self.offload),
                "DISK_JANITOR_WORKTREE_OFFLOAD_ROOT": str(self.offload_wt),
                # never the live PromptGolf registry, its holes or its command
                "DISK_JANITOR_WORKTREE_MAP": str(self.builder_map),
                "DISK_JANITOR_HELMCORTEX_ROOT": str(self.helm),
                "DISK_JANITOR_PROMPT_GOLF": str(self.golf),
                "FAKE_PG_MAP": str(self.builder_map),
                "FAKE_PG_LOG": str(self.golf_log),
                "TMPDIR": str(self.root / "scratch-tmp"),
                "DISK_JANITOR_WORKTREE_ROOT": str(self.home / "worktrees"),
                "DISK_JANITOR_REPOS": str(self.home / "repo"),
                "DISK_JANITOR_PODMAN_BIN": str(self.bin / "podman"),
                "DISK_JANITOR_ALLOW_SAME_DEVICE": "1",
                # never the real mailcortex: tests must not mail the fleet
                "DISK_JANITOR_MAILCORTEX_BIN": str(self.bin / "no-such-mailcortex"),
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
        left = [p for p in (self.home / ".local").rglob("*") if not p.is_dir()]
        self.assertEqual([(p.name, p.stat().st_size) for p in left], [("apply.lock", 0)], "only the empty run lock")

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
        proc = subprocess.Popen(["/bin/sh", str(fake), "install"], start_new_session=True)
        try:
            env = self.env()
            env["DISK_JANITOR_PGREP"] = shutil.which("pgrep")
            result = subprocess.run([str(CLEANER), "--report"], env=env, text=True, capture_output=True)
        finally:
            os.killpg(proc.pid, signal.SIGKILL)   # its own group: the shell and its sleep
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

    # --- routine targets (R-0088) ---------------------------------------------

    def age_tree(self, path: Path, days: float) -> None:
        stamp = time.time() - days * DAY
        for dirpath, dirnames, filenames in os.walk(path):
            for name in filenames + dirnames:
                os.utime(os.path.join(dirpath, name), (stamp, stamp), follow_symlinks=False)
        os.utime(path, (stamp, stamp))

    def git(self, cwd: Path, *args: str, age_days: float = 10) -> str:
        env = os.environ.copy()
        stamp = "@%d +0000" % (time.time() - age_days * DAY)
        env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(self.home),
                    "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
        return subprocess.run(["git", "-C", str(cwd), *args], env=env, text=True,
                              capture_output=True, check=True).stdout.strip()

    def make_repo(self) -> Path:
        repo = self.home / "repo"
        repo.mkdir(parents=True)
        self.git(repo, "init", "-q", "-b", "master")
        (repo / "a.txt").write_text("a\n")
        self.git(repo, "add", "a.txt")
        self.git(repo, "commit", "-q", "-m", "base")
        return repo

    def add_worktree(self, repo: Path, name: str) -> Path:
        wt = self.home / "worktrees" / name
        wt.parent.mkdir(parents=True, exist_ok=True)
        self.git(repo, "worktree", "add", "-q", "-b", "b/" + name.replace(" ", "-"), str(wt), "master")
        return wt

    def age_worktree(self, repo: Path, wt: Path, days: float) -> None:
        self.age_tree(wt, days)
        self.age_tree(Path(self.git(wt, "rev-parse", "--absolute-git-dir")), days)   # git renames odd names

    def test_tmp_offload_moves_only_idle_unheld_entries_with_a_manifest(self) -> None:
        old = self.make_entry(self.tmproot, "old-build", 10, 4096)
        young = self.make_entry(self.tmproot, "young-build", 1, 4096)
        kept = self.make_entry(self.tmproot, "claude-1000", 30, 4096)
        result = self.run_cleaner("--report")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would move", result.stdout)
        self.assertTrue(old.exists(), "report mode must change nothing")
        result = self.run_cleaner("--apply", "--skip", "worktrees", "--skip", "guix-generations")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())
        self.assertTrue(kept.exists(), "session plumbing patterns are never moved")
        moved = list(self.offload.glob("tmp-sweep-*/old-build/data.bin"))
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0].read_bytes(), b"x" * 4096)
        manifest = (self.offload / "MANIFEST.md").read_text()
        self.assertIn(str(old), manifest)
        self.assertIn("0 differences", manifest)

    def test_tmp_holds_marker_keep_list_and_the_bunta_quarantine(self) -> None:
        marked = self.make_entry(self.tmproot, "marked-dir", 10, 16)
        (marked / ".janitor-keep").write_text("")
        self.age_tree(marked, 10)
        listed = self.tmproot / "listed.tar"
        listed.write_bytes(b"t" * 32)
        os.utime(listed, (time.time() - 10 * DAY,) * 2)
        quarantine = self.make_entry(self.tmproot, "bunta", 30, 16)
        loose = self.make_entry(self.tmproot, "loose", 10, 16)
        keep = self.home / ".config/disk-janitor/keep"
        keep.parent.mkdir(parents=True)
        keep.write_text("# held by hand\n%s\n" % listed)
        result = self.run_cleaner("--apply", "--skip", "worktrees", "--skip", "guix-generations")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marked.exists())
        self.assertTrue(listed.exists())
        self.assertTrue(quarantine.exists(), "the Bunta 2.5 quarantine is held by name")
        self.assertFalse(loose.exists(), "the holds must not stop ordinary sweeping")

    def test_a_worktree_on_the_keep_list_is_kept(self) -> None:
        repo = self.make_repo()
        wt = self.add_worktree(repo, "listed-tree")
        self.age_worktree(repo, wt, 4)
        keep = self.home / ".config/disk-janitor/keep"
        keep.parent.mkdir(parents=True)
        keep.write_text(str(self.home / "worktrees") + "/listed-*\n")
        result = self.run_cleaner("--apply", "--skip", "tmp-offload", "--skip", "guix-generations")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wt.exists())

    def test_tmp_durability_names_big_kept_work_and_mails_once(self) -> None:
        work = self.tmproot / "lane-work"
        work.mkdir()
        for i in range(1001):
            (work / ("f%d" % i)).write_text("x")
        self.age_tree(work, 3)
        (work / "fresh").write_text("y")
        small = self.make_entry(self.tmproot, "small", 3, 16)
        mail_log = self.root / "mail.log"
        fake_mc = self.bin / "mailcortex"
        fake_mc.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> '" + str(mail_log) + "'\ncat >> '" + str(mail_log) + "'\n", encoding="utf-8")
        fake_mc.chmod(0o755)
        env = self.env()
        env["DISK_JANITOR_MAILCORTEX_BIN"] = str(fake_mc)
        result = subprocess.run([str(CLEANER), "--report"], env=env, text=True, capture_output=True)
        self.assertIn(str(work), result.stdout)
        self.assertNotIn(str(small), result.stdout.split("tmp-durability", 1)[-1])
        self.assertFalse(mail_log.exists(), "report mode sends nothing")
        result = subprocess.run([str(CLEANER), "--apply", "--skip", "tmp-offload", "--skip", "worktrees",
                                 "--skip", "guix-generations"], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = mail_log.read_text()
        self.assertNotRegex(sent, r"R-008[89]")
        self.assertIn("This report grants no permission", sent)
        self.assertIn("--to hermes@kikin.helm", sent)
        self.assertIn(str(work), sent)
        self.assertTrue(work.exists(), "the durability check never moves or removes anything")

    def test_tmp_offload_keeps_an_entry_holding_a_socket(self) -> None:
        import socket
        holder = self.make_entry(self.tmproot, "sock-dir", 10, 16)
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(holder / "s"))
        sock.close()
        self.age_tree(holder, 10)
        result = self.run_cleaner("--apply", "--skip", "worktrees", "--skip", "guix-generations")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((holder / "s").exists())
        self.assertIn("socket", result.stderr)

    def test_offload_refuses_a_root_on_the_root_disk_and_keeps_the_original(self) -> None:
        old = self.make_entry(self.tmproot, "old-build", 10, 64)
        env = self.env()
        env["DISK_JANITOR_ALLOW_SAME_DEVICE"] = "0"
        env["DISK_JANITOR_ROOT_DEVICE_PATH"] = str(self.root)
        result = subprocess.run([str(CLEANER), "--apply", "--skip", "worktrees", "--skip", "guix-generations"],
                                env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(old.exists())
        self.assertIn("frees nothing", result.stderr)
        self.assertEqual(list(self.offload.iterdir()), [])

    def test_worktrees_retire_merged_clean_move_unlanded_and_keep_the_rest(self) -> None:
        repo = self.make_repo()
        merged = self.add_worktree(repo, "merged-clean")
        unlanded = self.add_worktree(repo, "unlanded")
        (unlanded / "u.txt").write_text("u\n")
        self.git(unlanded, "add", "u.txt")
        self.git(unlanded, "commit", "-q", "-m", "unlanded work")
        unlanded_head = self.git(unlanded, "rev-parse", "HEAD")
        dirty_young = self.add_worktree(repo, "dirty-young")
        (dirty_young / "a.txt").write_text("changed\n")
        marked = self.add_worktree(repo, "marked")
        (marked / ".janitor-keep").write_text("")
        for wt in (merged, marked):
            self.age_worktree(repo, wt, 2)
        self.age_worktree(repo, unlanded, 4)
        self.add_builder("unlanded")
        result = self.run_cleaner("--report")
        self.assertIn("would retire", result.stdout)
        self.assertIn("would move %s " % unlanded, result.stdout)
        self.assertTrue(merged.exists(), "report mode must change nothing")
        self.assertFalse(unlanded.is_symlink(), "report mode must change nothing")
        result = self.run_cleaner("--apply", "--skip", "tmp-offload", "--skip", "guix-generations")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(merged.exists())
        self.assertEqual(self.git(repo, "branch", "--list", "b/merged-clean"), "b/merged-clean")
        dst = self.offload_wt / "unlanded"
        self.assertTrue(unlanded.is_symlink(), result.stderr)
        self.assertEqual(os.path.realpath(unlanded), str(dst.resolve()))
        self.assertEqual(self.git(unlanded, "rev-parse", "HEAD"), unlanded_head)
        self.assertIn(str(dst), self.git(repo, "worktree", "list"), "git records where it really is")
        self.assertEqual((dst / "u.txt").read_text(), "u\n")
        self.assertIn("B:unlanded", (self.offload / "MANIFEST.md").read_text())
        self.assertFalse(dirty_young.is_symlink())
        self.assertEqual((dirty_young / "a.txt").read_text(), "changed\n")
        self.assertTrue(marked.exists() and not marked.is_symlink())

    def test_a_merged_tree_with_uncommitted_work_is_moved_not_removed(self) -> None:
        repo = self.make_repo()
        wt = self.add_worktree(repo, "merged-dirty")
        (wt / "a.txt").write_text("precious\n")
        self.age_worktree(repo, wt, 4)
        self.add_builder("merged-dirty")
        result = self.run_cleaner("--apply", "--skip", "tmp-offload", "--skip", "guix-generations")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.offload_wt / "merged-dirty" / "a.txt").read_text(), "precious\n")
        self.assertEqual((wt / "a.txt").read_text(), "precious\n")
        self.assertTrue(wt.is_symlink())

    def test_daily_run_reminds_each_lane_to_land_its_idle_worktrees(self) -> None:
        repo = self.make_repo()
        wt = self.add_worktree(repo, "nano-idle")
        self.git(repo, "branch", "-m", "b/nano-idle", "nano/idle")
        (wt / "n.txt").write_text("n\n")
        self.git(wt, "add", "n.txt")
        self.git(wt, "commit", "-q", "-m", "unlanded")
        self.age_worktree(repo, wt, 2)
        mail_log = self.root / "mail.log"
        fake_mc = self.bin / "mailcortex-fake"
        fake_mc.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> '" + str(mail_log) + "'\ncat >> '" + str(mail_log) + "'\n", encoding="utf-8")
        fake_mc.chmod(0o755)
        env = self.env()
        env["DISK_JANITOR_MAILCORTEX_BIN"] = str(fake_mc)
        args = [str(CLEANER), "--apply", "--skip", "tmp-offload", "--skip", "tmp-durability", "--skip", "guix-generations"]
        subprocess.run(args, env=env, text=True, capture_output=True)
        self.assertFalse(mail_log.exists(), "only the daily --always run reminds")
        result = subprocess.run(args + ["--always"], env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = mail_log.read_text()
        self.assertNotRegex(sent, r"R-008[89]")
        self.assertIn("This report grants no permission", sent)
        self.assertIn("--to nano@kikin.helm", sent)
        self.assertIn("nano-idle: 1 commit(s) not on master", sent)
        self.assertTrue(wt.exists(), "a 2-day-idle unlanded tree is reminded, not moved")

    # --- what counts as use of a worktree (R-0422) ----------------------------

    WORKTREES_ONLY = ("--apply", "--skip", "tmp-tests", "--skip", "tmp-offload",
                      "--skip", "tmp-durability", "--skip", "guix-generations")

    def lines_about(self, out: str, path: Path) -> list[str]:
        return [line for line in out.splitlines()
                if re.match(r"\s*(keep|would retire|retired|would move|moved) %s[ (:]" % re.escape(str(path)), line)]

    def idle_tree(self, repo: Path, name: str, days: float = 3) -> Path:
        wt = self.add_worktree(repo, name)
        self.age_worktree(repo, wt, days)
        return wt

    def test_git_status_and_searches_do_not_count_as_use(self) -> None:
        repo = self.make_repo()
        wt = self.idle_tree(repo, "looked-at")
        # what git status, a search or an editor probe leave behind: a rewritten index and
        # fresh folder dates, with no file in the tree changed
        os.utime(repo / ".git/worktrees/looked-at/index")
        (wt / "probe.swp").write_text("x")
        (wt / "probe.swp").unlink()
        os.utime(wt)
        os.utime(repo / ".git/worktrees/looked-at")
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(wt.exists(), result.stderr)

    def test_a_changed_file_and_a_moved_head_count_as_use(self) -> None:
        repo = self.make_repo()
        (repo / ".git/info/exclude").write_text("*.log\n")
        written = self.idle_tree(repo, "written")
        (written / "run.log").write_text("ignored, but somebody ran something here\n")
        moved = self.idle_tree(repo, "head-moved")
        self.git(moved, "checkout", "-q", "--detach", age_days=0)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(written.exists())
        self.assertTrue(moved.exists())
        self.assertRegex(self.lines_about(result.stderr, written)[0], r"used 0h ago: file run\.log changed")
        self.assertRegex(self.lines_about(result.stderr, moved)[0], r"used 0h ago: HEAD moved")

    def test_every_kept_tree_gets_one_line_with_its_reasons_and_a_total(self) -> None:
        repo = self.make_repo()
        free = self.idle_tree(repo, "free")
        held = self.idle_tree(repo, "builder-held")
        dirty = self.idle_tree(repo, "dirty")
        (dirty / "new.txt").write_text("n")
        unlanded = self.add_worktree(repo, "ahead")
        self.git(unlanded, "commit", "-q", "--allow-empty", "-m", "ahead")
        busy = self.idle_tree(repo, "busy")
        fresh = self.add_worktree(repo, "fresh")
        outside = self.root / "elsewhere-tree"
        self.git(repo, "worktree", "add", "-q", "-b", "b/outside", str(outside), "master")
        self.write_builders(("repo", "b/builder-held", "some-hole"), ("other", "b/free", "not-this-repo"))
        proc = subprocess.Popen(["sleep", "60"], cwd=busy)
        try:
            result = self.run_cleaner("--report")
        finally:
            proc.kill()
            proc.wait()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        expected = {
            free: "all commits on master",
            held: "(hole some-hole)",
            dirty: "1 uncommitted path(s)",
            unlanded: "1 commit(s) not on master",
            busy: "a live process is inside it",
            fresh: "used 0h ago",
            outside: "outside ",
        }
        for path, reason in expected.items():
            lines = self.lines_about(out, path)
            self.assertEqual(len(lines), 1, "%s\n%s" % (path, out))
            self.assertIn(reason, lines[0])
        total = re.search(r"^target worktrees: would free (\d+) bytes by retiring 1 tree\(s\) and moving 1 to \S+, keeping 5", out, re.M)
        self.assertIsNotNone(total, out)
        self.assertGreater(int(total.group(1)), 0)

    def test_sizes_are_space_on_disk_and_idle_trees_say_how_long(self) -> None:
        # 200 one-byte files are 200 bytes long and 800 KiB on disk; only the second is freed
        repo = self.make_repo()
        (repo / ".git/info/exclude").write_text("small/\n")
        for name in ("free", "held"):
            wt = self.add_worktree(repo, name)
            (wt / "small").mkdir()
            for i in range(200):
                (wt / "small" / str(i)).write_text("x")
            self.age_worktree(repo, wt, 3)
        self.write_builders(("repo", "b/held", "h"))
        out = self.run_cleaner("--report").stdout
        (held,) = self.lines_about(out, self.home / "worktrees/held")
        self.assertIn("last used 3d ago", held)
        for name in ("free", "held"):
            (line,) = self.lines_about(out, self.home / "worktrees" / name)
            self.assertGreaterEqual(int(re.search(r"\((\d+) bytes\)", line).group(1)), 200 * 4096, line)

    # --- moving idle work to the scratch disk (R-0088, R-0422) ----------------

    def add_builder(self, name: str, hole: str | None = None) -> None:
        entries = json.loads(self.builder_map.read_text())["entries"]
        entries.append({"repo": "repo", "branch": "b/" + name.replace(" ", "-"), "hole": hole or name})
        self.builder_map.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        self.make_hole(hole or name)

    def hole_file(self, name: str) -> Path:
        return self.helm / "ROOTS/PromptGolf/courses/HelmCortex/holes/active" / (name + ".json")

    def make_hole(self, name: str) -> None:
        path = self.hole_file(name)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"id": name}), encoding="utf-8")
            self.worked_on(name, 30)

    def worked_on(self, name: str, days_ago: float) -> None:
        stamp = time.time() - days_ago * DAY
        os.utime(self.hole_file(name), (stamp, stamp))

    def entry(self, name: str) -> dict | None:
        branch = "b/" + name.replace(" ", "-")
        found = [e for e in json.loads(self.builder_map.read_text())["entries"] if e["branch"] == branch]
        return found[0] if found else None

    def work_tree(self, repo: Path, name: str = "work", days: float = 4, bound: bool = True) -> Path:
        """A worktree holding every kind of work: a commit, staged, unstaged, deleted,
        mode-changed, untracked and ignored files, and a link."""
        exclude = repo / ".git/info/exclude"
        exclude.write_text("ignored/\n")
        if not (repo / "gone.txt").exists():
            for extra in ("gone.txt", "tool.sh"):
                (repo / extra).write_text(extra)
                self.git(repo, "add", extra)
            self.git(repo, "commit", "-q", "-m", "more")
        wt = self.add_worktree(repo, name)
        (wt / "committed.txt").write_text("c\n")
        self.git(wt, "add", "committed.txt")
        self.git(wt, "commit", "-q", "-m", "unlanded")
        (wt / "staged.txt").write_text("s\n")
        self.git(wt, "add", "staged.txt")
        (wt / "a.txt").write_text("unstaged\n")
        (wt / "gone.txt").unlink()
        (wt / "tool.sh").chmod(0o755)
        (wt / "un tracked \u00e9.txt").write_text("u\n")
        (wt / "ignored").mkdir()
        (wt / "ignored/secret.env").write_text("i\n")
        (wt / "link").symlink_to("a.txt")
        self.age_worktree(repo, wt, days)
        if bound:
            self.add_builder(name)
        return wt

    def status_of(self, wt: Path) -> str:
        return (self.git(wt, "--no-optional-locks", "status") + "\n---\n" +
                self.git(wt, "--no-optional-locks", "status", "--porcelain=v2", "--branch",
                         "--ignored", "--untracked-files=all"))

    def assert_not_moved(self, wt: Path) -> None:
        self.assertFalse(wt.is_symlink(), "the original stays")
        self.assertTrue((wt / "committed.txt").is_file())
        self.assertEqual(sorted(p.name for p in self.offload_wt.iterdir()), [], "no copy is left")
        self.assertEqual(list(wt.parent.glob("*.janitor-moving-*")), [])

    def test_a_moved_tree_works_from_its_old_path_with_the_same_git_status(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        dst = self.offload_wt / "work"
        self.assertTrue(wt.is_symlink(), result.stderr)
        self.assertEqual(self.status_of(wt), before)
        self.assertEqual((wt / "ignored/secret.env").read_text(), "i\n")
        self.assertEqual(os.readlink(wt / "link"), "a.txt")
        self.assertEqual(list(wt.parent.glob("*.janitor-moving-*")), [])
        (line,) = [l for l in result.stderr.splitlines() if l.startswith("  moved %s " % wt)]
        self.assertRegex(line, r"\(\d+ bytes\): .*1 commit\(s\) not on master.*last used 4d ago -> %s$" % re.escape(str(dst)))
        row, = [l for l in (self.offload / "MANIFEST.md").read_text().splitlines() if "| B:work |" in l]
        for part in (str(wt), str(dst), "not on master", "move back: `"):
            self.assertIn(part, row)
        self.assertRegex(row, r"\| \d+ \|")
        self.git(wt, "commit", "-q", "-m", "work goes on", age_days=0)
        self.assertIn(str(dst), self.git(repo, "worktree", "list"), "git records where it really is")

    def test_the_manifest_command_moves_it_back(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "there and back")
        before = self.status_of(wt)
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.is_symlink())
        row, = [l for l in (self.offload / "MANIFEST.md").read_text().splitlines() if "move back:" in l]
        command = row.split("move back: `", 1)[1].split("`", 1)[0]
        done = subprocess.run(["bash", "-c", command], env=self.env(), text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, command + done.stderr)
        self.assertFalse(wt.is_symlink())
        self.assertTrue(wt.is_dir())
        self.assertEqual(self.status_of(wt), before)
        self.assertEqual(list(self.offload_wt.iterdir()), [])
        self.assertNotIn("locked", self.git(repo, "worktree", "list", "--porcelain"))

    def test_a_tree_with_a_checked_out_submodule_still_works_behind_the_link(self) -> None:
        # a submodule finds its git record by a relative path, which a link would break
        repo = self.make_repo()
        library = self.root / "library"
        library.mkdir()
        self.git(library, "init", "-q", "-b", "master")
        (library / "lib.txt").write_text("lib\n")
        self.git(library, "add", "lib.txt")
        self.git(library, "commit", "-q", "-m", "lib")
        allow = ("-c", "protocol.file.allow=always")
        self.git(repo, *allow, "submodule", "add", "-q", str(library), "vendor/library")
        self.git(repo, "commit", "-q", "-m", "submodule")
        wt = self.add_worktree(repo, "with-sub")
        self.git(wt, *allow, "submodule", "update", "-q", "--init")
        self.add_builder("with-sub")
        self.assertRegex((wt / "vendor/library/.git").read_text(), r"^gitdir: \.\./")
        (wt / "vendor/library/lib.txt").write_text("changed inside\n")
        self.age_worktree(repo, wt, 4)
        before = self.status_of(wt)
        inner = self.git(wt / "vendor/library", "--no-optional-locks", "status", "--porcelain")
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wt.is_symlink(), result.stderr)
        self.assertEqual(self.status_of(wt), before)
        self.assertEqual(self.git(wt / "vendor/library", "--no-optional-locks", "status", "--porcelain"), inner)

    def test_a_moved_tree_survives_git_prune_while_the_drive_is_away(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.is_symlink())
        away = self.root / "unplugged"
        self.offload_wt.rename(away)
        try:
            out = self.run_cleaner("--report").stdout
            self.assertIn("cannot be reached", self.lines_about(out, wt)[0])
            self.git(repo, "worktree", "prune", "--expire=now")
        finally:
            away.rename(self.offload_wt)
        self.assertEqual(self.status_of(wt), before)

    def test_a_moved_tree_is_never_retired_or_moved_again(self) -> None:
        repo = self.make_repo()
        wt = self.add_worktree(repo, "later-landed")
        self.git(wt, "commit", "-q", "--allow-empty", "-m", "unlanded")
        self.age_worktree(repo, wt, 4)
        self.add_builder("later-landed")
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.git(repo, "merge", "-q", "--ff-only", "b/later-landed")
        self.age_worktree(repo, wt, 30)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wt.is_symlink() and wt.is_dir())
        self.assertIn("already moved", self.lines_about(result.stderr, wt)[0])
        self.assertEqual([p.name for p in self.offload_wt.iterdir()], ["later-landed"])

    def test_work_moves_only_after_72_idle_hours(self) -> None:
        repo = self.make_repo()
        resting = self.work_tree(repo, "resting", days=2.5)
        out = self.run_cleaner("--report").stdout
        self.assertIn("moves after 72h", self.lines_about(out, resting)[0])
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(list(self.offload_wt.iterdir()), [])

    # --- moved trees are tracked in PromptGolf (R-0424) -----------------------

    def test_the_move_is_recorded_and_read_back_before_the_original_goes(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        seen = self.root / "at-removal"
        result = self.run_with_override(
            'eval "real_$(declare -f remove_tree)"\n'
            'remove_tree() { case "$1" in *.janitor-moving-*) cp "$BUILDER_MAP" %s ;; esac; real_remove_tree "$1"; }' % seen)
        self.assertEqual(result.returncode, 0, result.stderr)
        dst = self.offload_wt / "work"
        [recorded] = [e for e in json.loads(seen.read_text())["entries"] if e["branch"] == "b/work"]
        self.assertEqual([(m["from"], m["to"]) for m in recorded["moves"]], [(str(wt), str(dst))])
        self.assertIn("disk-janitor", recorded["moves"][0]["by"])
        self.assertIn("not on master", recorded["moves"][0]["why"])
        self.assertIn("locked promptgolf-moved from:%s" % wt, self.git(repo, "worktree", "list", "--porcelain"))
        self.assertIn("(hole work)", [l for l in result.stderr.splitlines() if l.startswith("  moved %s " % wt)][0])

    def test_a_move_promptgolf_will_not_record_leaves_the_tree(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        for fault, reason in (("record-move", "PromptGolf would not record the move"),
                              ("record-silently", "the PromptGolf record does not read back")):
            with self.subTest(fault=fault):
                env = dict(self.env(), FAKE_PG_FAIL=fault)
                result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env,
                                        text=True, capture_output=True)
                self.assertIn(reason, self.lines_about(result.stderr, wt)[0])
                self.assert_not_moved(wt)
                self.assertEqual(self.status_of(wt), before)
                self.assertIn(str(wt), self.git(repo, "worktree", "list"))
                self.assertNotIn("moves", self.entry("work"))

    def test_an_idle_tree_promptgolf_does_not_know_is_adopted_then_moved(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "adopt-me", bound=False)
        self.make_hole("adopt-me")
        report = self.run_cleaner("--report").stdout
        self.assertIn("needs adopting into HelmCortex/adopt-me", self.lines_about(report, wt)[0])
        self.assertIsNone(self.entry("adopt-me"), "a dry run adopts nothing")
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.is_symlink(), result.stderr)
        self.assertEqual(self.entry("adopt-me")["hole"], "adopt-me")
        # the calls that write; `activity` and --help only read
        calls = [c for c in self.golf_log.read_text().splitlines()
                 if c.split()[0] in ("adopt", "record-move") and "--help" not in c]
        self.assertEqual([c.split()[0] for c in calls], ["adopt", "record-move"])
        self.assertIn("adopt HelmCortex adopt-me --worktree %s" % wt, calls[0])

    def test_a_tree_that_cannot_be_adopted_stays_with_the_reason(self) -> None:
        repo = self.make_repo()
        nameless = self.work_tree(repo, "no-hole-here", bound=False)
        taken = self.work_tree(repo, "taken", bound=False)
        refused = self.work_tree(repo, "refused", bound=False)
        self.make_hole("taken")
        self.make_hole("refused")
        self.write_builders(("repo", "b/someone-else", "taken"))
        env = dict(self.env(), FAKE_PG_FAIL="adopt")
        result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env, text=True, capture_output=True)
        for wt, reason in ((nameless, "no open hole is named no-hole-here"),
                           (taken, "hole HelmCortex/taken already has a builder"),
                           (refused, "PromptGolf refused to adopt it: adopt: refused by the test")):
            (line,) = self.lines_about(result.stderr, wt)
            self.assertIn(reason, line)
            self.assertFalse(wt.is_symlink(), result.stderr)
        self.assertEqual(list(self.offload_wt.iterdir()), [])

    def test_a_run_stopped_after_the_record_takes_the_record_back(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        result = self.run_with_override(
            'eval "real_$(declare -f load_builders)"\n'
            'load_builders() { real_load_builders; '
            'if [ -n "$SWITCH_DST" ] && [ "${#MOVED_HOME[@]}" -gt 0 ]; then kill -TERM $$; fi; }')
        self.assertNotEqual(result.returncode, 0)
        self.assert_not_moved(wt)
        self.assertEqual(self.status_of(wt), before)
        moves = self.entry("work")["moves"]
        self.assertEqual([m["to"] for m in moves], [str(self.offload_wt / "work"), str(wt)], result.stderr)
        self.assertNotIn("locked", self.git(repo, "worktree", "list", "--porcelain"))

    def test_an_older_prompt_golf_is_never_left_with_a_half_done_adoption(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "adopt-me", bound=False)
        self.make_hole("adopt-me")
        env = dict(self.env(), FAKE_PG_FAIL="no-record-move")
        result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env, text=True, capture_output=True)
        self.assertIn("cannot record a move", self.lines_about(result.stderr, wt)[0])
        self.assertIsNone(self.entry("adopt-me"))
        self.assertFalse(wt.is_symlink())

    def test_every_idle_tree_shows_its_hole_or_that_it_needs_adopting(self) -> None:
        repo = self.make_repo()
        bound = self.work_tree(repo, "bound-tree")
        unbound = self.work_tree(repo, "unbound-tree", bound=False)
        clean = self.idle_tree(repo, "clean-unknown")
        out = self.run_cleaner("--report").stdout
        self.assertIn("(hole bound-tree)", self.lines_about(out, bound)[0])
        self.assertIn("not in PromptGolf, would need adopting", self.lines_about(out, unbound)[0])
        self.assertIn("not in PromptGolf", self.lines_about(out, clean)[0])

    # --- read again just before acting (review finding 6) ----------------------

    def when_measured(self, wt: Path, body: str) -> subprocess.CompletedProcess[str]:
        """Run body once after the tree has been read and judged, before anything happens to it."""
        flag = self.root / "injected"
        flag.unlink(missing_ok=True)
        return self.run_with_override(
            'eval "real_$(declare -f path_bytes)"\n'
            'path_bytes() { if [ "$1" = %s ] && [ ! -e %s ]; then : > %s; { %s; } >/dev/null 2>&1; fi; real_path_bytes "$1"; }'
            % (wt, flag, flag, body))

    def test_anything_that_changes_mid_run_keeps_a_tree_about_to_be_retired(self) -> None:
        repo = self.make_repo()
        (repo / ".git/info/exclude").write_text("*.local\n")
        (repo / "base2.txt").write_text("2")
        self.git(repo, "add", "base2.txt")
        self.git(repo, "commit", "-q", "-m", "second")
        opened = json.dumps({"entries": [{"repo": "repo", "branch": "b/opened", "hole": "h"}]})
        cases = {
            "opened": ("echo '%s' > %s" % (opened, self.builder_map), "PromptGolf entry changed"),
            "committed": ("GIT_COMMITTER_DATE=@1700000000+0000 git -C {wt} -c user.name=t -c user.email=t@t "
                          "commit -q --allow-empty -m late", "HEAD moved"),
            "ignored": ("touch -d '2026-01-01' {wt}/keys.local", "ignored files changed"),
            "unlanded": ("git -C %s update-ref refs/heads/master HEAD~1" % repo, "landed state changed"),
        }
        for name, (body, reason) in cases.items():
            with self.subTest(change=name):
                self.write_builders()
                wt = self.idle_tree(repo, name)
                result = self.when_measured(wt, body.replace("{wt}", str(wt)))
                self.assertTrue((self.root / "injected").exists(), result.stderr)
                self.assertTrue(wt.is_dir(), result.stderr)
                self.assertIn(reason, self.lines_about(result.stderr, wt)[0])
                self.git(repo, "worktree", "remove", "--force", str(wt))

    def test_a_commit_before_the_copy_keeps_a_tree_about_to_be_moved(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        result = self.when_measured(wt, "GIT_COMMITTER_DATE=@1700000000+0000 git -C %s -c user.name=t "
                                        "-c user.email=t@t commit -q --allow-empty -m late" % wt)
        self.assertIn("HEAD moved", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)

    # --- retired trees lose their ignored files (review finding 7) -------------

    def test_retiring_says_that_ignored_files_are_deleted_for_good(self) -> None:
        repo = self.make_repo()
        (repo / ".git/info/exclude").write_text("*.local\n")
        wt = self.add_worktree(repo, "has-secrets")
        (wt / "keys.local").write_text("k")
        self.age_worktree(repo, wt, 3)
        said = "git-ignored files are deleted too and cannot be brought back"
        self.assertIn(said, self.lines_about(self.run_cleaner("--report").stdout, wt)[0])
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertFalse(wt.exists())
        line = self.lines_about(result.stderr, wt)[0]
        self.assertIn(said, line)
        self.assertIn("keys.local", line)
        [row] = [l for l in (self.offload / "MANIFEST.md").read_text().splitlines() if "RETIRED:has-secrets" in l]
        self.assertIn(said, row)
        self.assertIn("keys.local", row)

    # --- a copy cut off by a signal (review finding 8) --------------------------

    def stop_during_the_copy(self, signal_name: str, *args: str) -> subprocess.CompletedProcess[str]:
        fake = self.bin / "rsync"
        fake.write_text('#!/bin/sh\n%s "$@"\nkill -%s "$JANITOR_PID"\n' % (shutil.which("rsync"), signal_name))
        fake.chmod(0o755)
        driver = self.root / "driver.sh"
        driver.write_text("#!/usr/bin/env bash\nset -euo pipefail\nDISK_JANITOR_NO_MAIN=1\nsource %s\n"
                          "export JANITOR_PID=$$\nmain %s\n" % (CLEANER, " ".join(args or self.WORKTREES_ONLY)))
        driver.chmod(0o755)
        try:
            return subprocess.run([str(driver)], env=self.env(), text=True, capture_output=True)
        finally:
            fake.unlink()

    def test_a_stopped_copy_is_removed_and_written_up(self) -> None:
        repo = self.make_repo()
        for signal_name in ("TERM", "INT", "HUP"):
            with self.subTest(signal=signal_name):
                wt = self.work_tree(repo, "stopped-" + signal_name)
                result = self.stop_during_the_copy(signal_name)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(list(self.offload_wt.iterdir()), [], result.stderr)
                rows = [l for l in (self.offload / "MANIFEST.md").read_text().splitlines()
                        if str(self.offload_wt / wt.name) in l]
                self.assertIn("PENDING:", rows[0])
                self.assertIn("ABANDONED:", rows[-1])
                self.git(repo, "worktree", "remove", "--force", str(wt))

    def test_after_a_kill_the_next_run_reports_the_half_copy(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        result = self.stop_during_the_copy("KILL")
        self.assertNotEqual(result.returncode, 0)
        dst = self.offload_wt / "work"
        self.assertTrue(dst.is_dir(), "nothing could clean up")
        self.assertFalse(wt.is_symlink())
        for _ in range(2):   # it is reported until someone deals with it
            out = self.run_cleaner("--report").stdout
            [line] = [l for l in out.splitlines() if "half copy" in l]
            self.assertIn("rm -rf -- %s" % dst, line)
            self.assertIn(str(wt), line)
        shutil.rmtree(dst)
        self.assertNotIn("half copy", self.run_cleaner("--report").stdout)

    def test_a_killed_tmp_move_is_reported_too(self) -> None:
        old = self.make_entry(self.tmproot, "old-build", 10, 64)
        result = self.stop_during_the_copy("KILL", "--apply", "--skip", "tmp-tests", "--skip", "worktrees",
                                           "--skip", "guix-generations")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(old.is_dir())
        [line] = [l for l in self.run_cleaner("--report").stdout.splitlines() if "half copy" in l]
        self.assertIn(str(old), line)

    def test_a_kill_after_the_record_never_advises_removing_the_live_tree(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        self.run_with_override(
            'eval "real_$(declare -f manifest_row)"\n'
            'manifest_row() { case "$2" in B:*) kill -KILL $$ ;; esac; real_manifest_row "$@"; }')
        self.assertTrue(wt.is_symlink())
        out = self.run_cleaner("--report").stdout
        dst = self.offload_wt / "work"
        [line] = [l for l in out.splitlines() if str(dst) in l and "not written up" in l]
        self.assertIn("live tree", line)
        self.assertNotIn("rm -rf", out)

    def test_work_is_not_moved_when_the_map_or_the_process_list_cannot_be_read(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        self.builder_map.write_text("{broken")
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("cannot read the PromptGolf builder map", result.stderr)
        self.assert_not_moved(wt)
        self.write_builders()
        broken = self.bin / "python3"   # fails only for the process list: python3 -I -
        broken.write_text('#!/bin/sh\n[ "$#" = 2 ] && exit 1\nexec %s "$@"\n' % shutil.which("python3"))
        broken.chmod(0o755)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("cannot read the process list", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)

    def after_the_copy_is_verified(self, body: str) -> None:
        """Run body once, in the window between the verified copy and the switch."""
        fake = self.bin / "rsync"
        done = self.root / "injected"
        fake.write_text(
            "#!/bin/sh\n%s \"$@\"; rc=$?\n"
            "for a in \"$@\"; do if [ \"$a\" = --dry-run ] && [ ! -e %s ]; then : > %s\n%s\nfi; done\n"
            "exit $rc\n" % (shutil.which("rsync"), done, done, body))
        fake.chmod(0o755)

    def test_any_change_between_the_check_and_the_switch_abandons_the_move(self) -> None:
        repo = self.make_repo()
        cases = {
            "edit": "echo late >> '{wt}/a.txt'",
            "edit-kept-date": "cp -p '{wt}/a.txt' '{wt}/.d'; echo tsatngae > '{wt}/a.txt'; touch -r '{wt}/.d' '{wt}/a.txt'; rm '{wt}/.d'",
            "new-file": ": > '{wt}/late.txt'",
            "ignored-file": ": > '{wt}/ignored/late'",
            "deleted": "rm '{wt}/ignored/secret.env'",
            "index": "git -C '{wt}' add -A",
            "landed": "git -C '%s' merge -q --ff-only b/landed" % repo,
        }
        for name, command in cases.items():
            with self.subTest(change=name):
                wt = self.work_tree(repo, name)
                (self.root / "injected").unlink(missing_ok=True)
                self.after_the_copy_is_verified(command.format(wt=wt))
                result = self.run_cleaner(*self.WORKTREES_ONLY)
                self.assertTrue((self.root / "injected").exists(), result.stderr)
                self.assertIn("changed during the move; original kept", self.lines_about(result.stderr, wt)[0])
                self.assert_not_moved(wt)
                self.git(repo, "worktree", "remove", "--force", str(wt))

    def test_a_process_or_builder_arriving_during_the_copy_abandons_the_move(self) -> None:
        repo = self.make_repo()
        pidfile = self.root / "late.pid"
        map_entry = '{"entries":[{"repo":"repo","branch":"b/late-builder","hole":"h"}]}'
        cases = {
            "late-process": ("cd '{wt}' && setsid sleep 60 </dev/null >/dev/null 2>&1 & echo $! > %s; sleep 1" % pidfile,
                             "a process came into it"),
            "late-builder": ("echo '%s' > '%s'" % (map_entry, self.builder_map), "PromptGolf entry changed"),
            "lost-map": ("rm '%s'" % self.builder_map, "cannot read the PromptGolf builder map"),
        }
        for name, (command, reason) in cases.items():
            with self.subTest(arrival=name):
                self.write_builders()
                wt = self.work_tree(repo, name)
                (self.root / "injected").unlink(missing_ok=True)
                self.after_the_copy_is_verified(command.replace("{wt}", str(wt)))
                try:
                    result = self.run_cleaner(*self.WORKTREES_ONLY)
                finally:
                    if pidfile.exists():
                        os.kill(int(pidfile.read_text()), signal.SIGKILL)
                        pidfile.unlink()
                (line,) = self.lines_about(result.stderr, wt)
                self.assertIn("original kept", line)
                self.assertIn(reason, line)
                self.assert_not_moved(wt)
                self.git(repo, "worktree", "remove", "--force", str(wt))

    def run_with_override(self, override: str, **extra: str) -> subprocess.CompletedProcess[str]:
        driver = self.root / "driver.sh"
        driver.write_text("#!/usr/bin/env bash\nset -euo pipefail\nDISK_JANITOR_NO_MAIN=1\nsource %s\n%s\n"
                          "main %s\n" % (CLEANER, override, " ".join(self.WORKTREES_ONLY)))
        driver.chmod(0o755)
        return subprocess.run([str(driver)], env=dict(self.env(), **extra), text=True, capture_output=True)

    # --- killed outright at every step of a switch (Hermes, R-0422) -----------

    def killed(self, override: str = "", **extra: str) -> tuple[Path, Path, str]:
        """A tree whose move is cut off with SIGKILL where the override (or the stand-in) says."""
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        result = self.run_with_override("export JANITOR_PID=$$\n" + override, **extra)
        self.assertEqual(result.returncode, -9, "the run was not killed: " + result.stderr)
        return repo, wt, before

    def set_aside(self, wt: Path) -> list[Path]:
        return sorted(wt.parent.glob(wt.name + ".janitor-moving-*"))

    def moved_to(self) -> list[tuple[str, str]]:
        return [(m["from"], m["to"]) for m in self.entry("work").get("moves", [])]

    def assert_settled(self, repo: Path, wt: Path, before: str, out: str) -> None:
        """At its old place, or moved and tracked; and every other copy is named."""
        listed = self.git(repo, "worktree", "list", "--porcelain").splitlines()
        moves = self.moved_to()
        live = None
        if wt.is_symlink():
            live = Path(os.path.realpath(wt))
            self.assertIn("worktree %s" % live, listed, out)
            self.assertEqual(moves[-1], (str(wt), str(live)), out)
            self.assertIn("locked promptgolf-moved from:%s" % wt, listed, out)
            rows = (self.offload / "MANIFEST.md").read_text().splitlines()
            self.assertTrue([r for r in rows if "| B:work |" in r and "`%s`" % live in r], out)
        else:
            self.assertTrue(wt.is_dir(), out)
            self.assertIn("worktree %s" % wt, listed, out)
            self.assertTrue(not moves or moves[-1][1] == str(wt), "%s\n%s" % (moves, out))
            self.assertFalse([l for l in listed if l.startswith("locked promptgolf-moved")], out)
        self.assertEqual(self.status_of(wt), before, out)
        for copy in self.offload_wt.iterdir():
            if copy != live:
                self.assertIn(str(copy), out, "a copy on scratch nobody is told about")
        for aside in self.set_aside(wt):
            self.assertIn(str(aside), out, "a copy set aside nobody is told about")

    def next_run(self) -> str:
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout + result.stderr

    # where the run dies: name -> (bash override, extra environment)
    DIE = "kill -KILL $$"
    THEN = 'eval "real_$(declare -f %s)"\n%s() { real_%s "$@"; %s; }'
    ON_LINK = 'eval "real_$(declare -f tree_status)"\ntree_status() { %s }'
    ROLLBACK = {"FAKE_PG_FAIL": "record-move"}
    KILL_POINTS = {
        "set_aside": ("arrival() { kill -KILL $$; }", {}),
        "second_look_done": ("absolute_git_pointers() { kill -KILL $$; }", {}),
        "copy_made_ready": (THEN % ("absolute_git_pointers", "absolute_git_pointers", "absolute_git_pointers", DIE), {}),
        "link_made": (ON_LINK % 'if [ -L "$1" ]; then kill -KILL $$; fi; real_tree_status "$1";', {}),
        "status_matched": (ON_LINK % 'real_tree_status "$1"; if [ -L "$1" ]; then kill -KILL $$; fi;', {}),
        "git_repaired": ('git() { command git "$@"; case "$*" in *"worktree repair"*) kill -KILL $$ ;; esac; }', {}),
        "locked_not_recorded": ("", {"FAKE_PG_KILL": "before-write"}),
        "recorded_not_read_back": ("", {"FAKE_PG_KILL": "after-write"}),
        "read_back": ('eval "real_$(declare -f load_builders)"\nload_builders() { real_load_builders; '
                      'if [ -n "$SWITCH_DST" ] && [ "${#MOVED_HOME[@]}" -gt 0 ]; then kill -KILL $$; fi; }', {}),
        "manifest_row_written": ("log_action() { kill -KILL $$; }", {}),
        "removing_the_original": ('remove_tree() { case "$1" in *.janitor-moving-*) rm -f -- "$1/a.txt"; '
                                  'kill -KILL $$ ;; esac; rm -rf -- "$1"; }', {}),
        # and while a refused record is being undone
        "undo_link_removed": ('mv() { case "$3" in *.janitor-moving-*) kill -KILL $$ ;; esac; command mv "$@"; }', ROLLBACK),
        "undo_original_back": ('mv() { command mv "$@"; case "$3" in *.janitor-moving-*) kill -KILL $$ ;; esac; }', ROLLBACK),
        "undo_git_repaired": ('git() { command git "$@"; case "$*" in *"worktree repair -- $WORK") kill -KILL $$ ;; esac; }', ROLLBACK),
    }

    def check_kill(self, point: str) -> None:
        override, extra = self.KILL_POINTS[point]
        wt_path = self.home / "worktrees" / "work"
        repo, wt, before = self.killed("WORK=%s\n%s" % (wt_path, override), **extra)
        self.assert_settled(repo, wt, before, self.next_run())

    def test_a_kill_between_link_and_record_is_named_before_the_link(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["link_made"][0])
        (aside,) = self.set_aside(wt)
        dst = self.offload_wt / "work"
        self.assertTrue(wt.is_symlink() and self.moved_to() == [])
        state = self.status_of(wt)
        out = self.run_cleaner("--report").stdout
        (line,) = [l for l in out.splitlines() if l.startswith("interrupted")]
        self.assertIn(str(aside), line)
        self.assertLess(line.index(str(aside)), line.index(str(dst)), "the set-aside copy comes first")
        self.assertIn("PromptGolf has no record", line)
        self.assertEqual((wt.is_symlink(), self.set_aside(wt), self.status_of(wt)), (True, [aside], state),
                         "a dry run changes nothing")

    def test_a_clean_unrecorded_move_is_completed_and_the_record_read_back_first(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["git_repaired"][0])
        seen = self.root / "at-removal"
        result = self.run_with_override(
            'eval "real_$(declare -f remove_tree)"\n'
            'remove_tree() { case "$1" in *.janitor-moving-*) cp "$BUILDER_MAP" %s ;; esac; real_remove_tree "$1"; }' % seen)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("completed", result.stderr)
        [recorded] = [e for e in json.loads(seen.read_text())["entries"] if e["branch"] == "b/work"]
        self.assertEqual(recorded["moves"][-1]["to"], str(self.offload_wt / "work"))
        self.assertEqual(self.set_aside(wt), [])
        self.assert_settled(repo, wt, before, result.stderr)

    def test_a_record_that_will_not_take_puts_the_original_back(self) -> None:
        for fault in ("record-move", "record-silently"):
            with self.subTest(fault=fault):
                shutil.rmtree(self.home / "repo", ignore_errors=True)
                for folder in (self.home / "worktrees", self.offload_wt):
                    shutil.rmtree(folder, ignore_errors=True)
                    folder.mkdir()
                (self.offload / "MANIFEST.md").unlink(missing_ok=True)
                self.write_builders()
                repo, wt, before = self.killed(self.KILL_POINTS["link_made"][0])
                (aside,) = self.set_aside(wt)
                inode = aside.stat().st_ino
                # record nothing, and keep the run from moving the tree again afterwards
                result = self.run_with_override("move_worktree() { MOVE_WHY=held-for-the-test; return 1; }",
                                                FAKE_PG_FAIL=fault)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(wt.is_symlink(), result.stderr)
                self.assertEqual(wt.stat().st_ino, inode, "the original itself is back, not a copy of it")
                self.assert_settled(repo, wt, before, result.stderr)

    def test_copies_that_differ_are_left_alone_and_both_named(self) -> None:
        for where in ("copy", "original"):
            with self.subTest(changed=where):
                shutil.rmtree(self.home / "repo", ignore_errors=True)
                for folder in (self.home / "worktrees", self.offload_wt):
                    shutil.rmtree(folder, ignore_errors=True)
                    folder.mkdir()
                (self.offload / "MANIFEST.md").unlink(missing_ok=True)
                self.write_builders()
                repo, wt, before = self.killed(self.KILL_POINTS["link_made"][0])
                (aside,) = self.set_aside(wt)
                changed = (wt if where == "copy" else aside) / "ignored/late-note"
                changed.write_text("written after the kill")
                result = self.run_cleaner(*self.WORKTREES_ONLY)
                self.assertEqual(result.returncode, 1, "it needs a person, and the run says so")
                out = result.stderr
                (line,) = [l for l in out.splitlines() if "nothing changed" in l]
                for part in (str(wt), str(aside), str(self.offload_wt / "work"), "differ"):
                    self.assertIn(part, line)
                self.assertTrue(wt.is_symlink() and aside.is_dir() and changed.is_file(), out)
                self.assertEqual(self.moved_to(), [])

    def test_a_copy_being_made_by_a_live_run_is_left_alone(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["set_aside"][0])
        (aside,) = self.set_aside(wt)
        live = subprocess.Popen(["bash", "-c", "exec -a disk-janitor sleep 60"])
        try:
            time.sleep(0.2)
            renamed = aside.with_name("work.janitor-moving-%d" % live.pid)
            aside.rename(renamed)
            out = self.next_run()
        finally:
            live.kill()
            live.wait()
        self.assertTrue(renamed.is_dir() and not wt.exists(), out)
        self.assertIn("another run", out)

    def test_an_original_holding_something_the_live_tree_lacks_is_kept(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["recorded_not_read_back"][0],
                                       **self.KILL_POINTS["recorded_not_read_back"][1])
        (aside,) = self.set_aside(wt)
        (aside / "ignored/written-through-an-old-handle").write_text("only here")
        out = self.next_run()
        self.assertIn("holds something the live tree at %s does not: kept" % (self.offload_wt / "work"), out)
        self.assertTrue((aside / "ignored/written-through-an-old-handle").is_file())
        self.assert_settled(repo, wt, before, out)

    def test_a_copy_holding_more_than_its_original_is_not_offered_for_removal(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        dst = self.offload_wt / "work"
        shutil.copytree(wt, dst, symlinks=True)
        (dst / "only-in-the-copy").write_text("x")
        (self.offload / "MANIFEST.md").write_text(
            "| 2026-01-01 | PENDING:B:work | `%s` | `%s` | 1 | - | copy started t by pid 999999999, not verified |\n"
            % (wt, dst))
        out = self.run_cleaner("--report").stdout
        (line,) = [l for l in out.splitlines() if str(dst) in l and "half copy" in l]
        self.assertIn("compare them before removing it", line)
        self.assertNotIn("rm -rf", out)

    def test_an_original_with_a_process_inside_is_not_removed(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["git_repaired"][0])
        (aside,) = self.set_aside(wt)
        proc = subprocess.Popen(["sleep", "60"], cwd=aside)
        try:
            out = self.next_run()
        finally:
            proc.kill()
            proc.wait()
        self.assertTrue(aside.is_dir(), out)
        self.assertTrue([l for l in out.splitlines() if str(aside) in l and "a process is inside" in l], out)
        self.assert_settled(repo, wt, before, out)

    def test_a_copy_still_being_made_is_never_offered_for_removal(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        dst = self.offload_wt / "work"
        dst.mkdir()
        live = subprocess.Popen(["bash", "-c", "exec -a disk-janitor sleep 60"])
        try:
            time.sleep(0.2)
            (self.offload / "MANIFEST.md").write_text(
                "| 2026-01-01 | PENDING:B:work | `%s` | `%s` | 1 | - | copy started t by pid %d, not verified |\n"
                % (wt, dst, live.pid))
            out = self.run_cleaner("--report").stdout
        finally:
            live.kill()
            live.wait()
        (line,) = [l for l in out.splitlines() if str(dst) in l and "pid %d" % live.pid in l]
        self.assertIn("being copied", line)
        self.assertNotIn("rm -rf", out)
        self.assertIn("rm -rf -- %s" % dst, self.run_cleaner("--report").stdout, "once that run is gone")

    def test_a_copy_kept_for_comparison_is_named_by_every_later_run(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        self.run_with_override(
            'tree_status() { if [ -L "$1" ]; then echo late > "$1/written-through.txt"; echo different; else echo same; fi; }')
        dst = self.offload_wt / "work"
        self.write_builders()   # nothing moves it again in the report
        for _ in range(2):
            out = self.run_cleaner("--report").stdout
            self.assertTrue([l for l in out.splitlines() if str(dst) in l and "kept for comparison" in l], out)
        shutil.rmtree(dst)
        self.assertNotIn("kept for comparison", self.run_cleaner("--report").stdout)

    def test_two_runs_never_settle_the_same_move_together(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["git_repaired"][0])
        aside, inside, go = self.set_aside(wt), self.root / "inside", self.root / "go"
        first = self.root / "first.sh"
        first.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\nDISK_JANITOR_NO_MAIN=1\nsource %s\n"
            'eval "real_$(declare -f recover_interrupted_moves)"\n'
            "recover_interrupted_moves() { touch %s; while [ ! -e %s ]; do sleep 0.05; done; real_recover_interrupted_moves; }\n"
            "main %s\n" % (CLEANER, inside, go, " ".join(self.WORKTREES_ONLY)))
        first.chmod(0o755)
        run = subprocess.Popen([str(first)], env=self.env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.time() + 30
            while not inside.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(inside.exists(), "the first run never reached the settling")
            second = self.run_cleaner(*self.WORKTREES_ONLY)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertIn("another --apply run", second.stdout)
            self.assertEqual((self.set_aside(wt), self.moved_to()), (aside, []), "the second run touched the move")
        finally:
            go.touch()
            out, err = run.communicate(timeout=90)
        self.assertEqual(run.returncode, 0, err)
        self.assert_settled(repo, wt, before, out + err)
        self.assertEqual(len(self.moved_to()), 1)
        self.assertNotIn("another --apply run", self.next_run(), "the lock ends with its run")

    def test_killed_again_while_settling_is_settled_by_the_run_after(self) -> None:
        for point, extra in (("record", {"FAKE_PG_KILL": "after-write"}), ("removing", {})):
            with self.subTest(killed_while=point):
                shutil.rmtree(self.home / "repo", ignore_errors=True)
                for folder in (self.home / "worktrees", self.offload_wt):
                    shutil.rmtree(folder, ignore_errors=True)
                    folder.mkdir()
                (self.offload / "MANIFEST.md").unlink(missing_ok=True)
                self.golf_log.unlink(missing_ok=True)
                self.write_builders()
                repo, wt, before = self.killed(self.KILL_POINTS["git_repaired"][0])
                override = "export JANITOR_PID=$$"
                if point == "removing":
                    override += "\n" + self.KILL_POINTS["removing_the_original"][0]
                again = self.run_with_override(override, **extra)
                self.assertEqual(again.returncode, -9, again.stderr)
                self.assert_settled(repo, wt, before, self.next_run())

    def test_a_lock_left_by_a_killed_record_goes_when_the_original_goes_back(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["locked_not_recorded"][0],
                                       **self.KILL_POINTS["locked_not_recorded"][1])
        self.assertIn("locked promptgolf-moved", self.git(repo, "worktree", "list", "--porcelain"))
        result = self.run_with_override("move_worktree() { MOVE_WHY=held-for-the-test; return 1; }",
                                        FAKE_PG_FAIL="record-move")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(wt.is_symlink(), result.stderr)
        self.assert_settled(repo, wt, before, result.stderr)   # includes: no lock left

    def test_a_live_runs_own_undo_is_left_to_it(self) -> None:
        # the live run has the original back and has not yet taken its record back
        repo = self.make_repo()
        wt = self.work_tree(repo)
        dst = self.offload_wt / "work"
        shutil.copytree(wt, dst, symlinks=True)
        data = json.loads(self.builder_map.read_text())
        data["entries"][0]["moves"] = [{"from": str(wt), "to": str(dst), "by": "t", "why": "t", "at": "t"}]
        self.builder_map.write_text(json.dumps(data))
        hold = "move_worktree() { MOVE_WHY=held-for-the-test; return 1; }"
        live = subprocess.Popen(["bash", "-c", "exec -a disk-janitor sleep 60"])
        try:
            time.sleep(0.2)
            (self.offload / "MANIFEST.md").write_text(
                "| 2026-01-01 | PENDING:B:work | `%s` | `%s` | 1 | - | copy started t by pid %d, not verified |\n"
                % (wt, dst, live.pid))
            self.run_with_override(hold)
            self.assertEqual(len(self.moved_to()), 1, "the record is the live run's to change")
        finally:
            live.kill()
            live.wait()
        result = self.run_with_override(hold)
        self.assertEqual(self.moved_to()[-1], (str(dst), str(wt)), result.stderr)

    def test_a_tree_set_aside_goes_home_while_the_scratch_drive_is_away(self) -> None:
        # a power cut can leave the drive, and the manifest on it, unmounted at the next boot
        repo, wt, before = self.killed(self.KILL_POINTS["set_aside"][0])
        env = dict(self.env(), DISK_JANITOR_OFFLOAD_ROOT=str(self.root / "unplugged"),
                   DISK_JANITOR_WORKTREE_OFFLOAD_ROOT=str(self.root / "unplugged-trees"))
        result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env, text=True, capture_output=True)
        self.assertTrue(wt.is_dir() and not wt.is_symlink(), result.stderr)
        self.assertEqual(self.set_aside(wt), [])
        self.assertEqual(self.status_of(wt), before)

    def test_the_hourly_run_above_the_threshold_settles_it_too(self) -> None:
        repo, wt, before = self.killed(self.KILL_POINTS["set_aside"][0])
        result = self.run_cleaner("--apply", avail_kb=ABOVE_THRESHOLD_AVAIL_KB)
        self.assertIn("nothing to do", result.stdout)
        self.assertTrue(wt.is_dir() and not wt.is_symlink(), result.stderr)
        self.assert_settled(repo, wt, before, result.stderr)

    def test_after_one_move_the_next_tree_is_still_checked_and_no_scratch_file_is_left(self) -> None:
        # the second look once ran in a subshell and deleted the list the run was still using
        repo = self.make_repo()
        first = self.work_tree(repo, "a-first")
        busy = self.work_tree(repo, "b-busy")
        scratch = self.root / "mktemp"
        scratch.mkdir()
        env = self.env()
        env["TMPDIR"] = str(scratch)
        proc = subprocess.Popen(["sleep", "60"], cwd=busy)
        try:
            result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env, text=True, capture_output=True)
        finally:
            proc.kill()
            proc.wait()
        self.assertTrue(first.is_symlink(), result.stderr)
        self.assertFalse(busy.is_symlink(), result.stderr)
        self.assertIn("a live process is inside it", self.lines_about(result.stderr, busy)[0])
        self.assertEqual(list(scratch.iterdir()), [])

    def test_a_tree_whose_status_differs_after_the_switch_is_put_back(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        result = self.run_with_override('tree_status() { if [ -L "$1" ]; then echo different; else echo same; fi; }')
        self.assertIn("git status differs from the old path", result.stderr)
        self.assert_not_moved(wt)
        self.assertEqual(self.status_of(wt), before)

    def test_a_run_stopped_in_the_middle_of_a_switch_puts_the_tree_back(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        result = self.run_with_override('tree_status() { if [ -L "$1" ]; then kill -TERM $$; fi; echo same; }')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(wt.is_symlink(), result.stderr)
        self.assertEqual(self.status_of(wt), before)
        self.assertEqual(list(wt.parent.glob("*.janitor-moving-*")), [])

    def test_a_move_is_recorded_and_locked_before_the_spare_is_removed(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        before = self.status_of(wt)
        result = self.run_with_override(
            'eval "real_$(declare -f remove_tree)"\n'
            'remove_tree() { case "$1" in *.janitor-moving-*) kill -TERM $$ ;; *) real_remove_tree "$1" ;; esac; }')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(wt.is_symlink(), result.stderr)
        self.assertEqual(self.status_of(wt), before)
        self.assertIn("| B:work |", (self.offload / "MANIFEST.md").read_text())
        self.assertIn("locked", self.git(repo, "worktree", "list", "--porcelain"))
        (spare,) = wt.parent.glob("work.janitor-moving-*")
        line, = self.lines_about(self.run_cleaner("--report").stdout, wt)
        self.assertIn("already moved", line)
        self.assertIn(str(spare), line)

    def test_a_run_stopped_during_the_copy_leaves_no_half_copy(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        fake = self.bin / "rsync"
        fake.write_text("#!/bin/sh\n%s \"$@\"\nkill -TERM \"$JANITOR_PID\"\n" % shutil.which("rsync"))
        fake.chmod(0o755)
        result = self.run_with_override("export JANITOR_PID=$$")
        self.assertNotEqual(result.returncode, 0)
        self.assert_not_moved(wt)

    def test_something_new_at_the_old_path_never_hides_where_the_original_is(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        result = self.run_with_override(
            'arrival() { mkdir -p "$1"; echo new > "$1/new-here"; ARRIVAL_WHY="a test arrival"; }')
        (aside,) = wt.parent.glob("work.janitor-moving-*")
        self.assertTrue((aside / "committed.txt").is_file())
        self.assertEqual((wt / "new-here").read_text(), "new\n")
        self.assertIn("the original is at %s" % aside, result.stderr)
        later = self.run_cleaner("--report").stdout
        self.assertNotIn("rm -rf", later, "the copy is not offered up while the original is set aside")
        self.assertIn("the original is at %s" % aside, later)

    def test_a_copy_written_to_during_a_failed_switch_is_never_offered_for_removal(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        result = self.run_with_override(
            'tree_status() { if [ -L "$1" ]; then echo late > "$1/written-through.txt"; echo different; else echo same; fi; }')
        dst = self.offload_wt / "work"
        self.assertEqual((dst / "written-through.txt").read_text(), "late\n", result.stderr)
        self.assertFalse(wt.is_symlink())
        self.assertNotIn("rm -rf", self.run_cleaner("--report").stdout)
        self.assertIn("KEPT:B:work", (self.offload / "MANIFEST.md").read_text())

    def test_a_tree_left_aside_by_a_killed_run_is_named_with_the_way_back(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        aside = wt.with_name(wt.name + ".janitor-moving-123")
        wt.rename(aside)
        out = self.run_cleaner("--report").stdout
        (line,) = self.lines_about(out, wt)
        self.assertIn("mv -T -- %s %s" % (aside, wt), line)
        self.assertNotIn("prune", line)

    def test_a_tree_that_cannot_be_moved_whole_stays(self) -> None:
        repo = self.make_repo()
        outward = self.work_tree(repo, "outward")
        (outward / "out").symlink_to("../../repo/a.txt")
        unreadable = self.work_tree(repo, "unreadable")
        (unreadable / "locked-file").write_text("x")
        self.age_worktree(repo, outward, 4)
        self.age_worktree(repo, unreadable, 4)
        (unreadable / "locked-file").chmod(0o000)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("relative link out", self.lines_about(result.stderr, outward)[0])
        self.assertIn("original kept", self.lines_about(result.stderr, unreadable)[0])
        self.assertFalse(outward.is_symlink())
        self.assertFalse(unreadable.is_symlink())
        self.assertEqual(list(self.offload_wt.iterdir()), [])

    def test_a_tree_with_another_users_file_stays(self) -> None:
        # a copy made without root cannot keep the owner; creating one here needs root, so
        # the finder is replaced
        repo = self.make_repo()
        wt = self.work_tree(repo)
        result = self.run_with_override('foreign_entry() { echo "$1/a.txt"; }')
        self.assertIn("owned by another user", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)

    def test_git_reading_the_tree_during_the_switch_leaves_no_spare(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        # rewrite git's index after the link is in place, as a git status by someone else would
        result = self.run_with_override(
            'eval "real_$(declare -f tree_status)"\n'
            'tree_status() { real_tree_status "$1"; if [ -L "$1" ]; then git -C "$1" update-index --refresh >/dev/null 2>&1 || true; fi; }')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(wt.is_symlink(), result.stderr)
        self.assertEqual(list(wt.parent.glob("*.janitor-moving-*")), [], result.stderr)

    def test_work_stays_when_the_scratch_disk_is_not_a_separate_disk(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo)
        env = self.env()
        env["DISK_JANITOR_ALLOW_SAME_DEVICE"] = "0"
        env["DISK_JANITOR_ROOT_DEVICE_PATH"] = str(self.root)
        result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env, text=True, capture_output=True)
        self.assertIn("frees nothing", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)

    def test_an_open_builder_alone_does_not_keep_a_tree(self) -> None:
        repo = self.make_repo()
        plain = self.idle_tree(repo, "commissioned", days=4)
        self.add_builder("commissioned")
        marked = self.idle_tree(repo, "held-by-marker", days=4)
        (marked / ".janitor-keep").write_text("")
        self.add_builder("held-by-marker")
        listed = self.idle_tree(repo, "held-by-list", days=4)
        self.add_builder("held-by-list")
        self.age_worktree(repo, marked, 4)
        keep = self.home / ".config/disk-janitor/keep"
        keep.parent.mkdir(parents=True)
        keep.write_text("%s\n" % listed)
        report = self.run_cleaner("--report").stdout
        self.assertRegex(self.lines_about(report, plain)[0], r"would move .*\(hole commissioned\)")
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(plain.is_symlink() and plain.is_dir(), result.stderr)
        self.assertFalse(marked.is_symlink())
        self.assertFalse(listed.is_symlink())
        entry = self.entry("commissioned")
        self.assertEqual(entry["hole"], "commissioned", "the builder stays open")
        self.assertEqual([m["to"] for m in entry["moves"]], [str(self.offload_wt / "commissioned")])
        self.assertEqual(self.git(repo, "branch", "--list", "b/commissioned").strip("+ "), "b/commissioned")

    def test_a_builders_clean_tree_waits_72_hours_too(self) -> None:
        repo = self.make_repo()
        wt = self.idle_tree(repo, "resting-clean", days=1.5)
        self.add_builder("resting-clean")
        self.assertIn("moves after 72h", self.lines_about(self.run_cleaner("--report").stdout, wt)[0])
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.is_dir() and not wt.is_symlink())

    def test_promptgolf_activity_on_its_hole_keeps_a_tree(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "worked-on", days=10)
        self.worked_on("worked-on", 1)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertRegex(self.lines_about(result.stderr, wt)[0],
                         r"hole worked-on had PromptGolf activity 24h ago")
        self.assert_not_moved(wt)
        self.worked_on("worked-on", 4)
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.is_symlink())

    def test_a_tree_whose_hole_cannot_be_dated_stays(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "undated", days=10)
        env = dict(self.env(), FAKE_PG_FAIL="activity")
        result = subprocess.run([str(CLEANER), *self.WORKTREES_ONLY], env=env, text=True, capture_output=True)
        self.assertIn("cannot tell when hole undated was last used", self.lines_about(result.stderr, wt)[0])
        self.hole_file("undated").unlink()
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("no hole of that name", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)

    def test_activity_recorded_during_the_copy_abandons_the_move(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "swung", days=10)
        self.after_the_copy_is_verified("touch '%s'" % self.hole_file("swung"))
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("PromptGolf activity on its hole", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)

    def test_an_unknown_tree_is_not_adopted_into_a_hole_just_worked_on(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "fresh-hole", bound=False)
        self.make_hole("fresh-hole")
        self.worked_on("fresh-hole", 0.5)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("had PromptGolf activity 12h ago", self.lines_about(result.stderr, wt)[0])
        self.assertIsNone(self.entry("fresh-hole"))
        self.assert_not_moved(wt)

    def test_a_process_seen_inside_in_the_last_72_hours_keeps_a_tree(self) -> None:
        repo = self.make_repo()
        wt = self.work_tree(repo, "visited", days=10)
        seen = self.home / ".local/state/disk-janitor/worktree-processes"
        proc = subprocess.Popen(["sleep", "60"], cwd=wt)
        try:
            self.run_cleaner("--report")
            self.assertFalse(seen.exists(), "a dry run writes nothing")
            # the hourly run notes who is inside even when there is room and it does nothing else
            out = self.run_cleaner("--apply", avail_kb=ABOVE_THRESHOLD_AVAIL_KB).stdout
            self.assertIn("nothing to do", out)
        finally:
            proc.kill()
            proc.wait()
        self.assertIn(str(wt), seen.read_text())
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertIn("a process was inside it 0h ago", self.lines_about(result.stderr, wt)[0])
        self.assert_not_moved(wt)
        seen.write_text("%d\t%s\n" % (time.time() - 4 * DAY, wt))
        self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.is_symlink())

    def test_a_tree_that_left_its_builders_branch_is_never_retired(self) -> None:
        repo = self.make_repo()
        switched = self.add_worktree(repo, "switched")
        self.git(switched, "checkout", "-q", "-b", "side-quest")
        detached = self.add_worktree(repo, "detached")
        self.git(detached, "checkout", "-q", "--detach")
        for name, wt in (("switched", switched), ("detached", detached)):
            self.add_builder(name)
            self.age_worktree(repo, wt, 30)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        for name, wt in (("switched", switched), ("detached", detached)):
            self.assertTrue(wt.is_dir(), result.stderr)
            self.assertIn("b/%s, which has an open PromptGolf builder" % name, self.lines_about(result.stderr, wt)[0])

    def test_an_unreadable_builder_map_keeps_every_tree(self) -> None:
        repo = self.make_repo()
        wt = self.idle_tree(repo, "unknown", days=30)
        for content in (None, "{not json", '{"entries": [{"repo": "repo"}]}'):
            with self.subTest(content=content):
                if content is None:
                    self.builder_map.unlink()
                else:
                    self.builder_map.write_text(content)
                result = self.run_cleaner(*self.WORKTREES_ONLY)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(wt.exists())
                self.assertIn("cannot read the PromptGolf builder map", self.lines_about(result.stderr, wt)[0])

    def test_a_git_operation_in_progress_keeps_the_tree(self) -> None:
        repo = self.make_repo()
        wt = self.idle_tree(repo, "midway", days=30)
        (repo / ".git/worktrees/midway/rebase-merge").mkdir()
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertTrue(wt.exists())
        self.assertIn("git operation in progress", result.stderr)

    def test_retiring_a_tree_with_a_read_only_folder_leaves_nothing_behind(self) -> None:
        # git worktree remove deletes the tree's git record even when the files will not go
        repo = self.make_repo()
        (repo / ".git/info/exclude").write_text("cache/\n")
        wt = self.add_worktree(repo, "read-only-cache")
        (wt / "cache/pkg").mkdir(parents=True)
        (wt / "cache/pkg/f").write_text("x")
        self.age_worktree(repo, wt, 3)
        os.chmod(wt / "cache/pkg", 0o500)
        os.chmod(wt / "cache", 0o500)
        result = self.run_cleaner(*self.WORKTREES_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(wt.exists(), result.stderr)
        self.assertNotIn(str(wt), self.git(repo, "worktree", "list"))

    # --- read-only and unreadable entries leaving /tmp (R-0422) ----------------

    TMP_ONLY = ("--apply", "--skip", "tmp-tests", "--skip", "worktrees", "--skip", "guix-generations")

    def sweep_copies(self) -> list[Path]:
        return list(self.offload.glob("tmp-sweep-*/*"))

    def test_a_read_only_tree_is_moved_completely(self) -> None:
        old = self.make_entry(self.tmproot, "plugins", 10, 32)
        (old / "a/b").mkdir(parents=True)
        (old / "a/b/SKILL.md").write_text("skill")
        (old / "a/b/SKILL.md").chmod(0o444)
        self.age_tree(old, 10)
        for folder in (old / "a/b", old / "a", old):
            folder.chmod(0o555)
        result = self.run_cleaner(*self.TMP_ONLY)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists(), result.stderr)
        (copy,) = self.sweep_copies()
        self.assertEqual((copy / "a/b/SKILL.md").read_text(), "skill")
        self.assertEqual((copy / "a").stat().st_mode & 0o777, 0o555, "the copy keeps the modes")
        self.assertEqual((self.offload / "MANIFEST.md").read_text().count("| tmp:plugins |"), 1)

    def test_a_failed_copy_is_removed_and_the_reason_printed(self) -> None:
        old = self.make_entry(self.tmproot, "locked-file", 10, 32)
        (old / "secret.org").write_text("s")
        self.age_tree(old, 10)
        (old / "secret.org").chmod(0o000)
        result = self.run_cleaner(*self.TMP_ONLY)
        self.assertEqual(result.returncode, 1, "a failed move is reported by the exit status")
        self.assertTrue((old / "data.bin").exists())
        self.assertTrue((old / "secret.org").exists())
        self.assertEqual(self.sweep_copies(), [], "no half copy is left on the scratch disk")
        self.assertRegex(result.stderr, r"copy failed.*secret\.org.*half copy removed, original kept: %s" % re.escape(str(old)))

    def test_a_copy_that_does_not_verify_is_removed(self) -> None:
        old = self.make_entry(self.tmproot, "old-build", 10, 32)
        fake = self.bin / "rsync"
        fake.write_text("#!/bin/sh\nfor a in \"$@\"; do [ \"$a\" = --dry-run ] && { echo '>fc........ data.bin'; exit 0; }; done\n"
                        "exec %s \"$@\"\n" % shutil.which("rsync"))
        fake.chmod(0o755)
        result = self.run_cleaner(*self.TMP_ONLY)
        self.assertEqual(result.returncode, 1)
        self.assertTrue((old / "data.bin").exists())
        self.assertEqual(self.sweep_copies(), [])
        self.assertIn("half copy removed, original kept", result.stderr)

    def test_a_verified_copy_survives_a_source_that_will_not_go(self) -> None:
        old = self.make_entry(self.tmproot, "stuck", 10, 32)
        driver = self.root / "driver.sh"
        driver.write_text("#!/usr/bin/env bash\nset -euo pipefail\nDISK_JANITOR_NO_MAIN=1\nsource %s\n"
                          "remove_tree() { case \"$1\" in */tmproot/*) return 1 ;; esac; rm -rf -- \"$1\"; }\n"
                          "main --apply --skip tmp-tests --skip worktrees --skip guix-generations\n" % CLEANER)
        driver.chmod(0o755)
        result = subprocess.run([str(driver)], env=self.env(), text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        (copy,) = self.sweep_copies()
        self.assertEqual((copy / "data.bin").read_bytes(), b"x" * 32)
        self.assertIn("original only partly removed", (self.offload / "MANIFEST.md").read_text())

    # --- test leftovers in /tmp (R-0422) --------------------------------------

    TESTS_ONLY = ("--apply", "--skip", "tmp-offload", "--skip", "worktrees", "--skip", "guix-generations")

    def test_old_test_leftovers_are_removed_and_nothing_else(self) -> None:
        def leftover(name: str, age: int = 2) -> Path:
            return self.make_entry(self.tmproot, name, age, 64)

        gone = [leftover("ductor-restart-test-r_e37gjk"), leftover("worker-lane-safeguards-abcd1234"),
                leftover("wake-reconcile-0a1b2c3d"), leftover("voice-gate-test-Ab3xY9")]
        read_only = leftover("aura-wrapper-test-abcdefgh")
        (read_only / "d").mkdir()
        (read_only / "d/f").write_text("f")
        self.age_tree(read_only, 2)
        (read_only / "d").chmod(0o500)
        gone.append(read_only)
        kept = [
            leftover("ductor-restart-test-young123", age=0),
            leftover("ductor-restart-test-notes"),        # not a mkdtemp suffix
            leftover("tmpabcd1234"),                      # Python's default name: real work uses it too
            leftover("my-ductor-e2e-abcd1234"),
            leftover("wake-reconcile-review"),            # named by hand, not a mktemp shape
        ]
        marked = leftover("harness-guards-abcd1234")
        (marked / ".janitor-keep").write_text("")
        self.age_tree(marked, 2)
        checkout = leftover("ductor-e2e-checkout")
        (checkout / ".git").write_text("gitdir: /somewhere\n")
        self.age_tree(checkout, 2)
        busy = leftover("ductor-busy-test-abcd1234")
        outside = self.make_entry(self.root, "precious", 9, 16)
        link = self.tmproot / "ductor-e2e-abcd1234"
        link.symlink_to(outside)
        served = leftover("bunta-ops-att-abcd1234")
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(served / "s"))
        server.listen()
        self.age_tree(served, 2)
        kept += [marked, checkout, busy, outside, served]
        proc = subprocess.Popen(["sleep", "60"], cwd=busy)
        try:
            report = self.run_cleaner("--report")
            self.assertRegex(report.stdout, r"target tmp-tests: would free \d+ bytes in 5 test folder")
            for path in gone:
                self.assertTrue(path.exists(), "report mode must change nothing")
            result = self.run_cleaner(*self.TESTS_ONLY)
        finally:
            proc.kill()
            proc.wait()
            server.close()
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in gone:
            self.assertFalse(path.exists(), "%s\n%s" % (path, result.stderr))
        for path in kept:
            self.assertTrue(path.exists(), "%s\n%s" % (path, result.stderr))
        self.assertTrue(link.is_symlink())
        self.assertIn("target=tmp-tests", (self.home / ".local/state/disk-janitor/actions.log").read_text())

    def test_nothing_in_tmp_is_removed_when_processes_cannot_be_read(self) -> None:
        old = self.make_entry(self.tmproot, "ductor-e2e-abcd1234", 2, 16)
        broken = self.bin / "python3"
        broken.write_text("#!/bin/sh\nexit 1\n")
        broken.chmod(0o755)
        result = self.run_cleaner(*self.TESTS_ONLY)
        self.assertTrue(old.exists())
        self.assertIn("cannot read the process list", result.stderr)

    def test_guix_generations_and_podman_run_only_on_apply(self) -> None:
        self.run_cleaner("--report")
        self.assertFalse(self.podman_log.exists() and "prune" in self.podman_log.read_text())
        self.assertFalse(self.guix_log.exists() and "--delete-generations" in self.guix_log.read_text())
        result = self.run_cleaner("--apply", "--skip", "tmp-offload", "--skip", "worktrees")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("image prune -f", self.podman_log.read_text())
        guix = self.guix_log.read_text()
        self.assertIn("pull --delete-generations=30d", guix)
        self.assertIn("gc", guix.splitlines()[-1])

    def test_always_applies_above_the_threshold(self) -> None:
        old = self.make_entry(self.tmproot, "old-build", 10, 64)
        result = self.run_cleaner("--apply", avail_kb=ABOVE_THRESHOLD_AVAIL_KB)
        self.assertIn("nothing to do", result.stdout)
        self.assertTrue(old.exists())
        result = self.run_cleaner("--apply", "--always", "--skip", "worktrees", "--skip", "guix-generations",
                                  avail_kb=ABOVE_THRESHOLD_AVAIL_KB)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(old.exists())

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
            "40 4 * * * test-user umask 077; mkdir -p %s && HOME=%s PATH=%s flock -n %s/run.lock %s --apply --always >>%s/cron.log 2>&1\n"
            "25 * * * * test-user umask 077; mkdir -p %s && HOME=%s PATH=%s flock -n %s/run.lock %s --apply --min-free-gb 15 --skip guix-generations >>%s/cron.log 2>&1\n"
            % (cron_path, state_dir, self.home, cron_path, state_dir, CLEANER, state_dir,
               state_dir, self.home, cron_path, state_dir, CLEANER, state_dir)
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
        self.assertIn("--apply --always", result.stdout)
        self.assertIn("25 * * * *", result.stdout)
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


for _point in DiskJanitorTests.KILL_POINTS:
    setattr(DiskJanitorTests, "test_killed_at_%s_then_a_normal_run" % _point,
            lambda self, point=_point: self.check_kill(point))


if __name__ == "__main__":
    unittest.main()
