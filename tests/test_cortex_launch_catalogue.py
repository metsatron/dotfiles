"""Point 1: catalogue schema, validator, and org-to-overlay byte parity."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cortex_launch_testlib as tl  # noqa: E402


def valid_action():
    return {
        "id": "sample-health",
        "label": "Sample: health",
        "group": "sample",
        "argv": ["~/.local/bin/sample-health"],
        "workdir": "~",
        "roles": ["client", "hub"],
        "effect": "look",
        "confirm": False,
        "time_limit_seconds": 60,
    }


def valid_catalogue(actions=None):
    return {
        "schema": "dotcortex.cortex-launch.catalogue.v1",
        "revision": 1,
        "actions": actions if actions is not None else [valid_action()],
    }


def registry(roles=("hub", "client", "companion")):
    return {
        "schema": "fixture",
        "machines": [
            {"key": f"fixture-{index}", "hostnames": [f"fixture-{index}"],
             "ssh_alias": f"fixture-{index}", "role": role}
            for index, role in enumerate(roles)
        ],
    }


class CatalogueContent(unittest.TestCase):
    def setUp(self):
        self.data = json.loads((tl.ROOT / "all/.config/cortex-launch/catalogue.json").read_text())

    def test_catalogue_validates_against_the_real_machine_roles(self):
        result = tl.run([tl.CLI, "validate"])
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["action_count"] if "action_count" in summary else summary["actions"],
                         len(self.data["actions"]))

    def test_first_catalogue_has_the_source_backed_read_only_actions(self):
        ids = {action["id"] for action in self.data["actions"]}
        expected = {
            "pip-health", "pip-diff", "pipx-health", "npm-health", "npm-diff",
            "guix-search", "flatpak-diff", "snap-diff", "cargo-health", "cargo-diff",
            "appimage-health", "fleet-inventory", "telegram-export-pipeline",
        }
        self.assertTrue(expected.issubset(ids), expected - ids)
        forbidden = {"pip-apply", "npm-apply", "flatpak-apply", "snap-apply",
                     "cargo-apply", "appimage-update", "guix-pull", "guix-apply"}
        self.assertFalse(ids & forbidden)

    def test_every_action_is_fully_typed_and_never_a_shell_string(self):
        required = {"id", "label", "group", "argv", "workdir", "roles",
                    "effect", "confirm", "time_limit_seconds"}
        for action in self.data["actions"]:
            with self.subTest(action=action["id"]):
                self.assertEqual(set(action), required)
                self.assertIsInstance(action["argv"], list)
                self.assertTrue(action["argv"])
                self.assertTrue(all(isinstance(arg, str) for arg in action["argv"]))
                self.assertIn(action["effect"], ("look", "change"))
                self.assertIsInstance(action["confirm"], bool)
                self.assertIsInstance(action["time_limit_seconds"], int)
                self.assertTrue(set(action["roles"]).issubset({"hub", "client", "companion"}))

    def test_guix_search_carries_one_checked_word_and_telegram_asks_first(self):
        by_id = {action["id"]: action for action in self.data["actions"]}
        self.assertEqual(len(by_id["guix-search"]["argv"]), 2)
        self.assertNotIn(" ", by_id["guix-search"]["argv"][1])
        telegram = by_id["telegram-export-pipeline"]
        self.assertEqual(len(telegram["argv"]), 1)
        self.assertTrue(telegram["confirm"])
        self.assertEqual(telegram["effect"], "change")
        for action in self.data["actions"]:
            if action["id"] != "telegram-export-pipeline":
                self.assertEqual(action["effect"], "look")
                self.assertFalse(action["confirm"])


class ValidatorRefusals(unittest.TestCase):
    def validate_fixture(self, data, machines=None):
        with tl.tempdir() as tmp:
            tmp = Path(tmp)
            cat = tmp / "catalogue.json"
            reg = tmp / "registry.json"
            cat.write_text(json.dumps(data))
            reg.write_text(json.dumps(machines or registry()))
            env = tl.clean_env(CORTEX_LAUNCH_CATALOGUE=cat,
                               CORTEX_LAUNCH_MACHINE_REGISTRY=reg)
            return tl.run([tl.CLI, "validate"], env=env)

    def test_a_valid_fixture_passes(self):
        result = self.validate_fixture(valid_catalogue())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stale_schema_is_refused(self):
        data = valid_catalogue()
        data["schema"] = "dotcortex.cortex-launch.catalogue.v0"
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stale catalogue", result.stderr)

    def test_argv_must_be_a_list_not_a_shell_string(self):
        data = valid_catalogue()
        data["actions"][0]["argv"] = "~/.local/bin/sample-health --flag"
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("never a shell string", result.stderr)

    def test_duplicate_ids_are_refused(self):
        data = valid_catalogue([valid_action(), copy.deepcopy(valid_action())])
        data["actions"][1]["label"] = "Different label, same id"
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duplicate id", result.stderr)

    def test_duplicate_labels_are_allowed_because_id_is_the_selector(self):
        first = valid_action()
        second = valid_action()
        second["id"] = "sample-other"
        second["argv"] = ["~/.local/bin/sample-other"]
        data = valid_catalogue([first, second])
        result = self.validate_fixture(data)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unknown_machine_role_is_refused(self):
        data = valid_catalogue()
        data["actions"][0]["roles"] = ["client", "toaster"]
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("roles must be", result.stderr)

    def test_effect_must_be_look_or_change(self):
        data = valid_catalogue()
        data["actions"][0]["effect"] = "maybe"
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("effect", result.stderr)

    def test_confirm_must_be_a_boolean(self):
        data = valid_catalogue()
        data["actions"][0]["confirm"] = "yes"
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("confirm", result.stderr)

    def test_time_limit_must_be_positive_and_bounded(self):
        for bad in (0, -5, 99999, True):
            data = valid_catalogue()
            data["actions"][0]["time_limit_seconds"] = bad
            result = self.validate_fixture(data)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("time_limit_seconds", result.stderr)

    def test_guix_search_requires_exactly_one_checked_word(self):
        data = valid_catalogue()
        action = valid_action()
        action.update({"id": "guix-search", "argv": ["~/.local/bin/guix-search", "two words"]})
        data = valid_catalogue([action])
        result = self.validate_fixture(data)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("checked search word", result.stderr)

    def test_telegram_export_requires_no_arguments_confirmation_and_change(self):
        action = valid_action()
        action.update({"id": "telegram-export-pipeline",
                       "argv": ["~/.local/hx/bin/telegram-export-pipeline", "--list"],
                       "effect": "change", "confirm": True})
        result = self.validate_fixture(valid_catalogue([action]))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("without arguments", result.stderr)
        action["argv"] = ["~/.local/hx/bin/telegram-export-pipeline"]
        action["confirm"] = False
        result = self.validate_fixture(valid_catalogue([action]))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ask first", result.stderr)

    def test_workdir_rejects_relative_and_parent_paths(self):
        for bad in ("relative/dir", "~/../escape", ""):
            data = valid_catalogue()
            data["actions"][0]["workdir"] = bad
            result = self.validate_fixture(data)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("workdir", result.stderr)


class TangleParity(unittest.TestCase):
    def test_every_all_and_linux_tangle_target_matches_the_org_block_byte_for_byte(self):
        blocks = tl.tangle_blocks()
        self.assertTrue(blocks)
        checked = []
        for rel, body in blocks.items():
            if not (rel.startswith("all/") or rel.startswith("linux/")):
                continue
            path = tl.ROOT / rel
            self.assertTrue(path.is_file(), f"missing tangled target {rel}")
            self.assertEqual(path.read_text(), body, f"tangled output drift: {rel}")
            checked.append(rel)
        self.assertIn("all/.config/cortex-launch/catalogue.json", checked)
        self.assertIn("all/.local/bin/cortex-launch", checked)


if __name__ == "__main__":
    unittest.main()
