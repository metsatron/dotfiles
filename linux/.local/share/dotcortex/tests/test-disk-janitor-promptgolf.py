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
        (golf / "courses/HelmCortex/holes/active/idle-work.json").write_text(
            json.dumps({"id": "idle-work", "course": "HelmCortex"}))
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

    def test_adopt_move_list_and_move_back(self) -> None:
        before = self.git(self.tree, "--no-optional-locks", "status")
        skip = [word for target in OTHER_TARGETS for word in ("--skip", target)]
        out = self.run_ok(str(CLEANER), "--apply", *skip)
        self.assertTrue(self.tree.is_symlink(), out)
        place = self.scratch / "idle-work"
        self.assertEqual((self.entry()["hole"], self.entry()["branch"]), ("idle-work", "seat/idle-work"))
        self.assertEqual([(m["from"], m["to"]) for m in self.entry()["moves"]], [(str(self.tree), str(place))])
        self.assertIn("MOVED hole=idle-work DotCortex/seat/idle-work: now at %s" % place, self.doctor())
        [row] = [l for l in (self.offload / "MANIFEST.md").read_text().splitlines() if "move back: `" in l]
        self.run_ok("bash", "-c", row.split("move back: `", 1)[1].split("`", 1)[0])
        self.assertFalse(self.tree.is_symlink())
        self.assertFalse(place.exists())
        self.assertEqual(self.git(self.tree, "--no-optional-locks", "status"), before)
        self.assertEqual(len(self.entry()["moves"]), 2)
        self.assertNotIn("MOVED", self.doctor())
        self.assertNotIn("locked", self.git(self.repo, "worktree", "list", "--porcelain"))


if __name__ == "__main__":
    unittest.main()
