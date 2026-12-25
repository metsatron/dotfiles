"""Point 4: remote dispatch over the existing SSH transport with only the action id."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cortex_launch_testlib as tl  # noqa: E402
from test_cortex_launch_run import RunFixture  # noqa: E402


class RemoteDispatch(RunFixture):
    def setUp(self):
        super().setUp()
        tl.install_fake_ssh(self.bin)
        self.ssh_log = self.tmp / "ssh.log"

    def remote_env(self, **extra):
        env = self.env(CORTEX_LAUNCH_TEST_SSH_LOG=self.ssh_log, **extra)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        return env

    def test_remote_run_calls_ssh_with_the_id_only_and_no_local_terminal(self):
        env = self.remote_env()
        result = self.run_cli("run", "ok", "fixture-hub", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        records = tl.log_records(self.ssh_log)
        self.assertEqual(len(records), 1)
        args = records[0]["argv"]
        self.assertIn("BatchMode=yes", args)
        self.assertIn("PasswordAuthentication=no", args)
        self.assertIn("PreferredAuthentications=publickey", args)
        self.assertIn("ConnectTimeout=10", args)
        self.assertIn("fixture-hub", args)
        alias_index = args.index("fixture-hub")
        self.assertEqual(args[alias_index + 1:],
                         ["~/.local/bin/cortex-launch", "run", "ok"])
        self.assertNotIn(str(self.tmp / "tool-ok"), json.dumps(args))
        self.assertFalse(self.term_log.exists())
        self.assertEqual(tl.receipts(self.receipts()), [])

    def test_remote_run_does_not_require_a_local_desktop_session(self):
        env = self.remote_env()
        result = self.run_cli("run", "ok", "fixture-hub", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(tl.log_records(self.ssh_log)), 1)

    def test_remote_transport_uses_the_router_ssh_options(self):
        tl.write_json(self.router, tl.fixture_router({
            "BatchMode": "yes",
            "ConnectTimeout": "3",
        }))
        result = self.run_cli("run", "ok", "fixture-hub", env=self.remote_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        args = tl.log_records(self.ssh_log)[0]["argv"]
        self.assertIn("ConnectTimeout=3", args)
        self.assertNotIn("ConnectTimeout=10", args)

    def test_remote_confirm_action_still_sends_only_the_id(self):
        data = json.loads(self.catalogue.read_text())
        data["actions"].append(tl.fixture_action(
            "confirm-remote", [str(self.tmp / "tool-marker")], workdir=self.work,
            roles=["client", "hub"], effect="change", confirm=True))
        self.catalogue.write_text(json.dumps(data))
        result = self.run_cli("run", "confirm-remote", "fixture-hub", env=self.remote_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        args = tl.log_records(self.ssh_log)[0]["argv"]
        self.assertEqual(args[-3:], ["~/.local/bin/cortex-launch", "run", "confirm-remote"])
        self.assertNotIn("--confirm", args)
        self.assertFalse(self.marker.exists())

    def test_wrong_remote_role_refuses_before_ssh(self):
        result = self.run_cli("run", "ok", "fixture-companion", env=self.remote_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("wrong machine", result.stderr)
        self.assertFalse(self.ssh_log.exists())
        self.assertFalse(self.term_log.exists())

    def test_unknown_remote_target_refuses_before_ssh(self):
        result = self.run_cli("run", "ok", "fixture-mars", env=self.remote_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown target machine", result.stderr)
        self.assertFalse(self.ssh_log.exists())

    def test_unknown_id_refuses_before_ssh(self):
        result = self.run_cli("run", "not-an-action", "fixture-hub", env=self.remote_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown action id", result.stderr)
        self.assertFalse(self.ssh_log.exists())

    def test_failed_ssh_is_a_clear_refusal_and_never_falls_back_locally(self):
        env = self.remote_env(CORTEX_LAUNCH_TEST_SSH_RC="255")
        result = self.run_cli("run", "ok", "fixture-hub", env=env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("remote run on fixture-hub failed", result.stderr)
        self.assertFalse(self.term_log.exists())
        self.assertEqual(tl.receipts(self.receipts()), [])

    def test_stale_router_registry_refuses_before_ssh(self):
        router = json.loads(self.router.read_text())
        router["schema"] = "dotcortex.fleet-router.v1"
        self.router.write_text(json.dumps(router))
        result = self.run_cli("run", "ok", "fixture-hub", env=self.remote_env())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fleet router", result.stderr)
        self.assertFalse(self.ssh_log.exists())


if __name__ == "__main__":
    unittest.main()
