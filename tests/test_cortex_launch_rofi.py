"""Point 5: rofi-cortex lists actions in rofi -dmenu and selects by row position."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cortex_launch_testlib as tl  # noqa: E402

ROFI_CORTEX = tl.ROOT / "linux/.local/bin/rofi-cortex"

FAKE_LAUNCHER = r'''#!/usr/bin/env python3
import json, os, sys
mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode == "list":
    sys.stdout.write(open(os.environ["FAKE_CORTEX_CATALOGUE"], encoding="utf-8").read())
    sys.exit(0)
if mode == "run":
    with open(os.environ["FAKE_CORTEX_RUN_LOG"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps(sys.argv[2:]) + "\n")
    sys.exit(0)
sys.stderr.write("fake launcher: unknown mode\n")
sys.exit(64)
'''

FAKE_ROFI = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_ROFI_LOG"]
data = sys.stdin.read()
with open(log, "a", encoding="utf-8") as stream:
    stream.write(json.dumps({"argv": sys.argv[1:], "input": data}) + "\n")
mode = os.environ.get("FAKE_ROFI_MODE", "index")
if mode == "escape":
    sys.exit(1)
if mode == "index":
    sys.stdout.write(os.environ.get("FAKE_ROFI_INDEX", "0") + "\n")
elif mode == "text":
    sys.stdout.write(os.environ.get("FAKE_ROFI_TEXT", ""))
sys.exit(0)
'''


class RofiCortex(unittest.TestCase):
    def setUp(self):
        self._tmp = tl.tempdir("cl-rofi-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.launcher = tl.write_executable(self.bin / "cortex-launch", FAKE_LAUNCHER)
        self.rofi = tl.write_executable(self.bin / "rofi", FAKE_ROFI)
        self.rofi_log = self.tmp / "rofi.log"
        self.run_log = self.tmp / "run.log"
        self.owned = self.tmp / "must-not-exist"
        self.catalogue = self.tmp / "catalogue.json"
        actions = [
            tl.fixture_action("first-id", ["/bin/true"], label="Same label", group="g"),
            tl.fixture_action("second-id", ["/bin/true"], label="Same label", group="g"),
            tl.fixture_action("metachar-id", ["/bin/true"],
                              label=f"$(touch {self.owned})", group="g"),
        ]
        tl.write_json(self.catalogue, tl.fixture_catalogue(actions))

    def env(self, **overrides):
        values = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "CORTEX_LAUNCH_BIN": self.launcher,
            "CORTEX_LAUNCH_ROFI": self.rofi,
            "FAKE_CORTEX_CATALOGUE": self.catalogue,
            "FAKE_CORTEX_RUN_LOG": self.run_log,
            "FAKE_ROFI_LOG": self.rofi_log,
        }
        env = tl.clean_env(**values)
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def runs(self):
        if not self.run_log.exists():
            return []
        return [json.loads(line) for line in self.run_log.read_text().splitlines() if line]

    def rofi_calls(self):
        if not self.rofi_log.exists():
            return []
        return [json.loads(line) for line in self.rofi_log.read_text().splitlines() if line]

    def test_it_uses_rofi_dmenu_with_integer_position_format_and_no_custom_text(self):
        result = tl.run([sys.executable, ROFI_CORTEX], env=self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.rofi_calls()
        self.assertEqual(len(calls), 1)
        argv = calls[0]["argv"]
        self.assertIn("-dmenu", argv)
        self.assertIn("-no-custom", argv)
        self.assertEqual(argv[argv.index("-format") + 1], "i")
        self.assertEqual(calls[0]["input"].splitlines()[:2], ["Same label", "Same label"])
        self.assertEqual(self.runs(), [["first-id"]])

    def test_escape_starts_nothing(self):
        env = self.env(FAKE_ROFI_MODE="escape")
        result = tl.run([sys.executable, ROFI_CORTEX], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [])

    def test_two_equal_labels_stay_apart_by_position(self):
        env = self.env(FAKE_ROFI_MODE="index", FAKE_ROFI_INDEX="1")
        result = tl.run([sys.executable, ROFI_CORTEX], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [["second-id"]])
        lines = self.rofi_calls()[0]["input"].splitlines()
        self.assertEqual(lines.count("Same label"), 2)

    def test_first_duplicate_position_selects_the_first_id(self):
        env = self.env(FAKE_ROFI_MODE="index", FAKE_ROFI_INDEX="0")
        result = tl.run([sys.executable, ROFI_CORTEX], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [["first-id"]])

    def test_a_label_is_never_evaluated_as_text(self):
        env = self.env(FAKE_ROFI_MODE="index", FAKE_ROFI_INDEX="2")
        result = tl.run([sys.executable, ROFI_CORTEX], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.owned.exists(), "label text must never be executed")
        self.assertEqual(self.runs(), [["metachar-id"]])

    def test_non_integer_or_out_of_range_answers_start_nothing(self):
        for overrides in (
            {"FAKE_ROFI_MODE": "text", "FAKE_ROFI_TEXT": "Same label"},
            {"FAKE_ROFI_MODE": "text", "FAKE_ROFI_TEXT": "1; touch pwned"},
            {"FAKE_ROFI_MODE": "index", "FAKE_ROFI_INDEX": "99"},
            {"FAKE_ROFI_MODE": "index", "FAKE_ROFI_INDEX": "-1"},
        ):
            with self.subTest(overrides=overrides):
                if self.run_log.exists():
                    self.run_log.unlink()
                result = tl.run([sys.executable, ROFI_CORTEX], env=self.env(**overrides))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.runs(), [])

    def test_target_argument_is_passed_through_with_the_selected_id(self):
        env = self.env(FAKE_ROFI_MODE="index", FAKE_ROFI_INDEX="1")
        result = tl.run([sys.executable, ROFI_CORTEX, "fixture-hub"], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.runs(), [["second-id", "fixture-hub"]])


if __name__ == "__main__":
    unittest.main()
