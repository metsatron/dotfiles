"""Point 2: list, resolve, run, refusals, receipts and the visible terminal runner."""

from __future__ import annotations

import json
import os
import pty
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cortex_launch_testlib as tl  # noqa: E402


class RunFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tl.tempdir("cl-run-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.state = self.tmp / "state"
        self.term_log = self.tmp / "terminal.log"
        self.scan = self.tmp / "session-scan"
        self.scan.mkdir()
        tl.install_fake_terminal(self.bin, "kitty")

        self.marker = self.tmp / "marker.txt"
        tool_ok = tl.write_executable(self.tmp / "tool-ok", (
            "#!/usr/bin/env python3\n"
            "import os\n"
            "print('action-output')\n"
            "print('cwd=' + os.getcwd())\n"
        ))
        tool_fail = tl.write_executable(self.tmp / "tool-fail", (
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "print('failing-action-output')\n"
            "sys.exit(7)\n"
        ))
        tool_marker = tl.write_executable(self.tmp / "tool-marker", (
            "#!/usr/bin/env python3\n"
            f"open({str(self.marker)!r}, 'w').write('ran')\n"
            "print('marker-action-output')\n"
        ))
        tool_slow = tl.write_executable(self.tmp / "tool-slow", (
            "#!/usr/bin/env python3\n"
            "import time\n"
            "print('slow-start', flush=True)\n"
            "time.sleep(10)\n"
        ))

        self.catalogue = self.tmp / "catalogue.json"
        tl.write_json(self.catalogue, tl.fixture_catalogue([
            tl.fixture_action("ok", [tool_ok], workdir=self.work),
            tl.fixture_action("fail", [tool_fail], workdir=self.work),
            tl.fixture_action("confirm", [tool_marker], workdir=self.work,
                              effect="change", confirm=True),
            tl.fixture_action("slow", [tool_slow], workdir=self.work, limit=1),
            tl.fixture_action("missing", ["/nonexistent/cortex-launch-tool"], workdir=self.work),
            tl.fixture_action("hub-only", [tool_ok], workdir=self.work, roles=["hub"]),
        ]))
        self.registry = self.tmp / "registry.json"
        tl.write_json(self.registry, tl.fixture_registry())
        self.router = self.tmp / "router.json"
        tl.write_json(self.router, tl.fixture_router())

    def env(self, **overrides):
        values = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "CORTEX_LAUNCH_CATALOGUE": self.catalogue,
            "CORTEX_LAUNCH_MACHINE_REGISTRY": self.registry,
            "CORTEX_LAUNCH_ROUTER_REGISTRY": self.router,
            "CORTEX_LAUNCH_STATE": self.state,
            "CORTEX_LAUNCH_HOSTNAME": "fixture-client",
            "CORTEX_LAUNCH_TEST_TERMINAL_LOG": self.term_log,
            "CORTEX_LAUNCH_SESSION_SCAN": self.scan,
            "DISPLAY": ":99",
        }
        env = tl.clean_env(**values)
        env.pop("WAYLAND_DISPLAY", None)
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = str(value)
        return env

    def receipts(self):
        return self.state / "receipts"

    def run_cli(self, *args, env=None, input_text=None):
        return tl.run([tl.CLI, *args], env=env or self.env(), input_text=input_text)


class ListAndResolve(RunFixture):
    def test_list_prints_the_validated_json_catalogue(self):
        result = self.run_cli("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["schema"], "dotcortex.cortex-launch.catalogue.v1")
        ids = [action["id"] for action in data["actions"]]
        self.assertIn("ok", ids)
        self.assertEqual(data["actions"][0]["argv"], [str(self.tmp / "tool-ok")])

    def test_resolve_prints_one_action_json_and_refuses_unknown_id(self):
        result = self.run_cli("resolve", "confirm")
        self.assertEqual(result.returncode, 0, result.stderr)
        action = json.loads(result.stdout)
        self.assertEqual(action["id"], "confirm")
        self.assertTrue(action["confirm"])
        flagged = self.run_cli("resolve", "--id", "confirm")
        self.assertEqual(flagged.returncode, 0, flagged.stderr)
        self.assertEqual(json.loads(flagged.stdout)["id"], "confirm")
        missing = self.run_cli("resolve", "no-such-action")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("unknown action id", missing.stderr)
        self.assertEqual(missing.stdout, "")


class LocalRun(RunFixture):
    def test_run_opens_a_visible_terminal_runs_the_action_and_leaves_a_small_receipt(self):
        result = self.run_cli("run", "ok", "fixture-client")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(len(found), 1)
        receipt = found[0]
        self.assertEqual(set(receipt), {"id", "machine", "start", "end", "exit_code"})
        self.assertEqual(receipt["id"], "ok")
        self.assertEqual(receipt["machine"], "fixture-client")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertRegex(receipt["start"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(receipt["end"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertNotIn("action-output", json.dumps(receipt))
        logs = tl.terminal_log(self.term_log)
        self.assertEqual(len(logs), 1)
        self.assertIn("--directory", logs[0]["argv"])
        self.assertIn(str(self.work), logs[0]["argv"])
        self.assertIn("__run", logs[0]["argv"])
        self.assertIn("cwd=" + str(self.work), result.stdout)
        self.assertIn("action-output", result.stdout)
        self.assertIn("exit code: 0", result.stdout)

    def test_runner_reports_nonzero_exit_and_writes_it_to_the_receipt(self):
        result = self.run_cli("run", "fail", "fixture-client")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["exit_code"], 7)
        self.assertIn("failing-action-output", result.stdout)
        self.assertIn("exit code: 7", result.stdout)

    def test_run_without_target_defaults_to_the_current_machine(self):
        result = self.run_cli("run", "ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["machine"], "fixture-client")

    def test_run_accepts_named_id_and_machine_options(self):
        result = self.run_cli("run", "--id", "ok", "--machine", "fixture-client")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["id"], "ok")
        self.assertEqual(found[0]["machine"], "fixture-client")

    def test_time_limit_is_enforced_and_recorded(self):
        started = time.time()
        result = self.run_cli("run", "slow", "fixture-client")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1, timeout=5)
        self.assertEqual(found[0]["exit_code"], 124)
        self.assertLess(time.time() - started, 8)
        self.assertIn("exit code: 124", result.stdout)

    def test_confirm_action_does_not_start_without_yes(self):
        result = self.run_cli("run", "confirm", "fixture-client", input_text="no\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["exit_code"], 125)
        self.assertFalse(self.marker.exists())
        self.assertIn("nothing started", result.stdout)

    def test_confirm_action_starts_after_yes(self):
        result = self.run_cli("run", "confirm", "fixture-client", input_text="yes\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = tl.wait_for_receipts(self.receipts(), 1)
        self.assertEqual(found[0]["exit_code"], 0)
        self.assertTrue(self.marker.exists())
        self.assertIn("marker-action-output", result.stdout)

    def test_runner_keeps_an_interactive_window_open_at_the_exit_code(self):
        receipt = self.receipts() / "manual.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        master, slave = pty.openpty()
        try:
            process = subprocess.Popen(
                [str(tl.CLI), "__run", "ok", "fixture-client", str(receipt)],
                stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=self.env(), text=True, bufsize=1,
            )
            os.close(slave)
            slave = None
            output = ""
            deadline = time.time() + 5
            while time.time() < deadline:
                ready, _, _ = select.select([process.stdout], [], [], 0.1)
                if ready:
                    chunk = os.read(process.stdout.fileno(), 4096).decode("utf-8", "replace")
                    if not chunk:
                        break
                    output += chunk
                if "Press Enter to close" in output:
                    break
            self.assertIn("exit code: 0", output)
            self.assertIn("Press Enter to close", output)
            self.assertIsNone(process.poll(), "runner must wait before closing the window")
            os.write(master, b"\n")
            process.wait(timeout=5)
            self.assertEqual(process.returncode, 0)
            process.stdout.close()
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)


class Refusals(RunFixture):
    def assert_nothing_started(self, result, expected):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(expected, result.stderr)
        self.assertFalse(self.term_log.exists() and tl.terminal_log(self.term_log))
        self.assertEqual(tl.receipts(self.receipts()), [])

    def test_unknown_id_refuses_and_starts_nothing(self):
        self.assert_nothing_started(self.run_cli("run", "nope", "fixture-client"),
                                    "unknown action id")

    def test_stale_catalogue_refuses_and_starts_nothing(self):
        bad = json.loads(self.catalogue.read_text())
        bad["schema"] = "dotcortex.cortex-launch.catalogue.v0"
        self.catalogue.write_text(json.dumps(bad))
        self.assert_nothing_started(self.run_cli("run", "ok", "fixture-client"),
                                    "stale catalogue")

    def test_wrong_machine_role_refuses_and_starts_nothing(self):
        self.assert_nothing_started(self.run_cli("run", "hub-only", "fixture-client"),
                                    "wrong machine")

    def test_unknown_target_machine_refuses(self):
        self.assert_nothing_started(self.run_cli("run", "ok", "fixture-toaster"),
                                    "unknown target machine")

    def test_no_desktop_session_refuses_and_starts_nothing(self):
        env = self.env()
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        self.assert_nothing_started(self.run_cli("run", "ok", "fixture-client", env=env),
                                    "no desktop session")

    def test_missing_program_refuses_before_the_terminal_opens(self):
        self.assert_nothing_started(self.run_cli("run", "missing", "fixture-client"),
                                    "program missing or not executable")


if __name__ == "__main__":
    unittest.main()
