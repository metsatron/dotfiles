#!/usr/bin/env python3
#!/usr/bin/env python3

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[5]
CLEANER = ROOT / "linux/.local/bin/disk-janitor"
PROMPT_GOLF = Path(os.environ.get("DISK_JANITOR_TEST_PROMPTGOLF",
                                  Path.home() / "HelmCortex/FORGE/bin/prompt-golf"))
OTHER_TARGETS = ["npm-cache", "npx-cache", "user-cache", "tmp-tests", "tmp-offload",
                 "tmp-durability", "podman-images", "guix-generations"]


class RealPromptGolfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="disk-janitor-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.home, self.helm = root / "home", root / "helm"
        self.offload, self.scratch = root / "offload", root / "scratch"
        for folder in (self.home, self.offload, self.scratch, root / "tmproot"):
            folder.mkdir()
        golf = self.helm / "ROOTS/PromptGolf"
        (golf / "courses/HelmCortex/holes/active").mkdir(parents=True)
        self.holes = golf / "courses/HelmCortex/holes/active"
        for name in ("idle-work", "landed-work"):
            (self.holes / (name + ".json")).write_text(json.dumps(
                {"id": name, "course": "HelmCortex", "vault_note": "LOGS/%s.md" % name}))
            self.age_hole(name)
        self.map = golf / "registry/worktree-map.json"
        self.map.parent.mkdir()
        self.map.write_text('{"entries": []}')
        df = root / "df.txt"
        df.write_text("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                      "/dev/fixture 1000000000 500000000 10000000 50% /\n")
        self.env = dict(os.environ, HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                        GIT_COMMITTER_EMAIL="t@t",
                        DISK_JANITOR_HELMCORTEX_ROOT=str(self.helm),
                        DISK_JANITOR_PROMPT_GOLF=str(PROMPT_GOLF),
                        DISK_JANITOR_ROOT_DF_FILE=str(df),
                        DISK_JANITOR_TMP_ROOT=str(root / "tmproot"),
                        DISK_JANITOR_OFFLOAD_ROOT=str(self.offload),
                        DISK_JANITOR_WORKTREE_OFFLOAD_ROOT=str(self.scratch),
                        DISK_JANITOR_WORKTREE_ROOT=str(self.home / "worktrees"),
                        DISK_JANITOR_REPOS=str(self.home / "DotCortex"),
                        DISK_JANITOR_ALLOW_SAME_DEVICE="1")
        self.env.pop("DISK_JANITOR_WORKTREE_MAP", None)
        # a killed run cannot remove its own scratch files: keep them inside the fixture
        (root / "scratch-tmp").mkdir()
        self.env["TMPDIR"] = str(root / "scratch-tmp")
        self.repo = self.home / "DotCortex"
        old = "@%d +0000" % (time.time() - 10 * 86400)
        self.env.update(GIT_AUTHOR_DATE=old, GIT_COMMITTER_DATE=old)
        self.run_ok("git", "init", "-q", "-b", "master", str(self.repo))
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "base")
        self.tree = self.home / "worktrees/DotCortex/idle-work"
        self.tree.parent.mkdir(parents=True)
        self.git(self.repo, "worktree", "add", "-q", "-b", "seat/idle-work", str(self.tree))
        (self.tree / "unfinished.txt").write_text("half a thought\n")
        stamp = time.time() - 4 * 86400
        for folder, _, files in os.walk(self.tree):
            for name in files:
                os.utime(os.path.join(folder, name), (stamp, stamp))

    def age_hole(self, name: str, days: float = 10) -> None:
        stamp = time.time() - days * 86400
        os.utime(self.holes / (name + ".json"), (stamp, stamp))

    def golf(self, *args: str) -> str:
        done = subprocess.run([str(PROMPT_GOLF), *args], env=dict(self.env, HELMCORTEX_ROOT=str(self.helm)),
                              text=True, capture_output=True, timeout=300)
        self.assertEqual(done.returncode, 0, "%s\n%s%s" % (args, done.stdout, done.stderr))
        return done.stdout + done.stderr

    def run_ok(self, *args: str) -> str:
        done = subprocess.run(args, env=self.env, text=True, capture_output=True, timeout=300)
        self.assertEqual(done.returncode, 0, "%s\n%s%s" % (args, done.stdout, done.stderr))
        return done.stdout + done.stderr

    def git(self, tree: Path, *args: str) -> str:
        return self.run_ok("git", "-C", str(tree), *args)

    def entry(self) -> dict:
        [entry] = json.loads(self.map.read_text())["entries"]
        return entry

    def doctor(self) -> str:
        env = dict(self.env, HELMCORTEX_ROOT=str(self.helm))
        done = subprocess.run([str(PROMPT_GOLF), "doctor", "--fast", str(self.repo)], env=env,
                              text=True, capture_output=True, timeout=300)
        return done.stdout + done.stderr

    def janitor(self) -> str:
        skip = [word for target in OTHER_TARGETS for word in ("--skip", target)]
        return self.run_ok(str(CLEANER), "--apply", *skip)

    def moves(self, branch: str) -> list:
        [entry] = [e for e in json.loads(self.map.read_text())["entries"] if e["branch"] == branch]
        return [(m["from"], m["to"]) for m in entry.get("moves", [])]

    def killed_after_the_link(self) -> None:
        """SIGKILL the janitor once git points at the copy and PromptGolf has heard nothing."""
        self.golf("adopt", "HelmCortex", "idle-work", "--worktree", str(self.tree))
        driver = self.home.parent / "driver.sh"
        skip = " ".join("--skip " + target for target in OTHER_TARGETS)
        driver.write_text("#!/usr/bin/env bash\nset -euo pipefail\nDISK_JANITOR_NO_MAIN=1\nsource %s\n"
                          'git() { command git "$@"; case "$*" in *"worktree repair"*) kill -KILL $$ ;; esac; }\n'
                          "main --apply %s\n" % (CLEANER, skip))
        driver.chmod(0o755)
        done = subprocess.run([str(driver)], env=self.env, text=True, capture_output=True, timeout=300)
        self.assertEqual(done.returncode, -9, done.stderr)
        self.assertTrue(self.tree.is_symlink())
        self.assertEqual(self.moves("seat/idle-work"), [])

    def test_a_killed_move_is_completed_by_the_next_run(self) -> None:
        before = self.git(self.tree, "--no-optional-locks", "status")
        self.killed_after_the_link()
        out = self.janitor()
        self.assertIn("completed the interrupted move", out)
        place = self.scratch / "idle-work"
        self.assertEqual(self.moves("seat/idle-work"), [(str(self.tree), str(place))])
        self.assertIn("MOVED hole=idle-work DotCortex/seat/idle-work: now at %s" % place, self.doctor())
        self.assertEqual(list(self.tree.parent.glob("*.janitor-moving-*")), [])
        self.assertEqual(self.git(self.tree, "--no-optional-locks", "status"), before)

    def test_a_move_promptgolf_refuses_is_put_back(self) -> None:
        self.killed_after_the_link()
        self.map.write_text('{"entries": []}')   # the builder is gone: record-move must refuse
        out = self.janitor()
        self.assertIn("put the original back", out)
        self.assertIn("adopt it first", out)
        self.assertEqual(list(self.tree.parent.glob("*.janitor-moving-*")), [])
        # the same run then finds it idle, adopts it again and moves it, properly tracked
        self.assertTrue(self.tree.is_symlink(), out)
        self.assertEqual(len(self.moves("seat/idle-work")), 1)

    def test_swings_hold_builders_move_and_the_way_back(self) -> None:
        # a second builder whose work has landed: clean, on master, still open in PromptGolf
        landed = self.tree.with_name("landed-work")
        self.git(self.repo, "worktree", "add", "-q", "-b", "seat/landed-work", str(landed))
        stamp = time.time() - 4 * 86400
        for folder, _, files in os.walk(landed):
            for name in files:
                os.utime(os.path.join(folder, name), (stamp, stamp))
        self.golf("adopt", "HelmCortex", "landed-work", "--worktree", str(landed))
        self.golf("record-swing", "--hole", "idle-work", "--aimed", "look", "--session-id", "s1",
                  "--agent", "claude-code")
        before = self.git(self.tree, "--no-optional-locks", "status")

        out = self.janitor()
        self.assertFalse(self.tree.is_symlink(), out)
        self.assertIn("hole idle-work had PromptGolf activity 0h ago", out)
        self.assertTrue(landed.is_symlink(), out)
        self.assertEqual(self.moves("seat/landed-work"), [(str(landed), str(self.scratch / "landed-work"))])

        self.age_hole("idle-work")
        out = self.janitor()
        self.assertTrue(self.tree.is_symlink(), out)
        place = self.scratch / "idle-work"
        self.assertEqual(self.moves("seat/idle-work"), [(str(self.tree), str(place))])
        listed = self.doctor()
        for name, tree in (("idle-work", "idle-work"), ("landed-work", "landed-work")):
            self.assertIn("MOVED hole=%s DotCortex/seat/%s: now at %s" % (name, name, self.scratch / tree), listed)

        [row] = [l for l in (self.offload / "MANIFEST.md").read_text().splitlines()
                 if "| B:idle-work |" in l and "move back: `" in l]
        self.run_ok("bash", "-c", row.split("move back: `", 1)[1].split("`", 1)[0])
        self.assertFalse(self.tree.is_symlink())
        self.assertFalse(place.exists())
        self.assertEqual(self.git(self.tree, "--no-optional-locks", "status"), before)
        self.assertEqual(len(self.moves("seat/idle-work")), 2)
        self.assertNotIn("seat/idle-work: now at", self.doctor())


if __name__ == "__main__":
    unittest.main()
