"""Offline regression tests for the native Vibe peer launcher."""

import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import textwrap
import unittest


CLI = pathlib.Path(__file__).resolve().parents[3] / "bin" / "vibe-peer"
REPO = pathlib.Path(__file__).resolve().parents[5]
AGENT_PEER = REPO / "all" / ".local" / "bin" / "agent-peer"
SESSION_ID = "11111111-2222-3333-4444-555555555555"

FAKE_VIBE = """#!/bin/sh
set -eu
printf '%s\\n' "$@" > "$FAKE_VIBE_ARGS"
printf '%s\\n' "${VIBE_HOME:-}" > "$FAKE_VIBE_HOME_PATH"
root="${VIBE_HOME}/logs/session/unified/11111111-2222-3333-4444-555555555555"
mkdir -p "$root"
printf '{"session_id":"11111111-2222-3333-4444-555555555555","active_model":"mistral-medium-3.5","cwd":"%s"}\\n' "$PWD" > "$root/meta.json"
echo '{"role":"assistant","content":"fake"}'
exit "${FAKE_VIBE_EXIT:-0}"
"""

FAKE_AGENT_PEER = """#!/bin/sh
set -eu
printf '%s\\n' "$@" > "$FAKE_AGENT_PEER_ARGS"
echo '{"started":true}'
exit "${FAKE_AGENT_PEER_EXIT:-0}"
"""


class VibePeerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="vibe-peer-")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.home = self.root / "user-home"
        self.home.mkdir()
        self.state = self.root / "state"
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.fake_vibe = self.root / "vibe"
        self.fake_vibe.write_text(FAKE_VIBE, encoding="utf-8")
        self.fake_vibe.chmod(0o755)
        self.fake_agent_peer = self.root / "agent-peer"
        self.fake_agent_peer.write_text(FAKE_AGENT_PEER, encoding="utf-8")
        self.fake_agent_peer.chmod(0o755)
        self.args_file = self.root / "vibe-args"
        self.home_file = self.root / "vibe-home"
        self.peer_args_file = self.root / "peer-args"
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "VIBE_PEER_STATE_DIR": str(self.state),
            "VIBE_PEER_SKIP_KEYRING": "1",
            "FAKE_VIBE_ARGS": str(self.args_file),
            "FAKE_VIBE_HOME_PATH": str(self.home_file),
            "FAKE_AGENT_PEER_ARGS": str(self.peer_args_file),
            "FAKE_VIBE_EXIT": "0",
        }

    def run_cli(self, *argv, extra_env=None):
        environment = dict(self.env)
        environment.update(extra_env or {})
        return subprocess.run(
            [sys.executable, str(CLI), *argv],
            text=True,
            capture_output=True,
            env=environment,
            cwd=str(self.root),
        )

    def base_start(self, *extra, prompt="do the scoped task", extra_env=None):
        return self.run_cli(
            "start",
            "--task",
            "caddy-wave",
            "--identity",
            "vibe-builder",
            "--cwd",
            str(self.checkout),
            "--model",
            "mistral-medium-3.5",
            "--vibe-binary",
            str(self.fake_vibe),
            "--prompt",
            prompt,
            *extra,
            extra_env=extra_env,
        )

    def write_task_env(self, home=None):
        home = home or (self.state / "caddy-wave" / "vibe-home")
        home.mkdir(parents=True, exist_ok=True)
        (home / ".env").write_text("MISTRAL_API_KEY=fixture-not-a-key\n", encoding="utf-8")

    def read_args(self):
        return self.args_file.read_text(encoding="utf-8").splitlines()

    def test_dry_run_pins_model_and_bounded_approval(self):
        self.write_task_env()
        result = self.base_start("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        argv = payload["argv"]
        self.assertIn("--workdir", argv)
        self.assertIn("--agent", argv)
        self.assertEqual(argv[argv.index("--agent") + 1], "ask")
        self.assertNotIn("--auto-approve", argv)
        self.assertNotIn("--yolo", argv)
        self.assertNotIn("--trust", argv)
        self.assertTrue(payload["vibe_home"].startswith(str(self.state)))
        config = pathlib.Path(payload["vibe_home"]) / "config.toml"
        self.assertIn('active_model = "mistral-medium-3.5"', config.read_text())
        self.assertNotIn("do the scoped task", result.stdout)

    def test_missing_credential_is_refused_before_work(self):
        result = self.base_start()
        self.assertEqual(result.returncode, 2)
        self.assertIn("no Vibe credential", result.stderr)
        self.assertFalse((self.state / "caddy-wave" / "receipts").exists())

    def test_process_env_key_requires_explicit_opt_in(self):
        result = self.base_start("--dry-run", extra_env={"MISTRAL_API_KEY": "fixture"})
        self.assertEqual(result.returncode, 2)
        self.assertIn("paid Studio key", result.stderr)
        accepted = self.base_start(
            "--dry-run", "--allow-process-env-auth", extra_env={"MISTRAL_API_KEY": "fixture"}
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["auth_source"], "process-env")

    def test_task_identity_and_paths_are_validated(self):
        self.write_task_env()
        traversal = self.run_cli(
            "start", "--task", "../escape", "--identity", "vibe-builder",
            "--cwd", str(self.checkout), "--model", "mistral-medium-3.5",
            "--vibe-binary", str(self.fake_vibe), "--prompt", "x", "--dry-run",
        )
        self.assertEqual(traversal.returncode, 2)
        self.assertIn("task must match", traversal.stderr)
        bad_identity = self.run_cli(
            "start", "--task", "caddy-wave", "--identity", "bad identity",
            "--cwd", str(self.checkout), "--model", "mistral-medium-3.5",
            "--vibe-binary", str(self.fake_vibe), "--prompt", "x", "--dry-run",
        )
        self.assertEqual(bad_identity.returncode, 2)
        missing_cwd = self.run_cli(
            "start", "--task", "caddy-wave", "--identity", "vibe-builder",
            "--cwd", str(self.root / "absent"), "--model", "mistral-medium-3.5",
            "--vibe-binary", str(self.fake_vibe), "--prompt", "x", "--dry-run",
        )
        self.assertEqual(missing_cwd.returncode, 2)
        self.assertIn("does not exist", missing_cwd.stderr)

    def test_peer_id_must_match_native_identity(self):
        self.write_task_env()
        wrong_provider = self.base_start(
            "--dry-run", "--peer-id", "host.opencode.vibe-builder"
        )
        self.assertEqual(wrong_provider.returncode, 2)
        self.assertIn("provider must be 'vibe'", wrong_provider.stderr)
        wrong_identity = self.base_start(
            "--dry-run", "--peer-id", "host.vibe.someone-else"
        )
        self.assertEqual(wrong_identity.returncode, 2)
        self.assertIn("identity must match", wrong_identity.stderr)

    def test_global_vibe_home_is_refused(self):
        self.write_task_env()
        global_home = self.home / ".vibe"
        global_home.mkdir()
        result = self.base_start("--dry-run", "--vibe-home", str(global_home))
        self.assertEqual(result.returncode, 2)
        self.assertIn("task-local", result.stderr)

    def test_forbidden_approval_is_rejected(self):
        for approval in ("auto-approve", "yolo"):
            result = self.base_start("--dry-run", "--approval", approval)
            self.assertEqual(result.returncode, 2)
            self.assertIn("invalid choice", result.stderr)

    def test_successful_run_records_resumable_receipt(self):
        self.write_task_env()
        result = self.base_start("--capture")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["session"]["session_id"], SESSION_ID)
        self.assertEqual(receipt["auth_source"], "task-env-file")
        self.assertTrue(pathlib.Path(receipt["stdout_path"]).is_file())
        self.assertEqual(pathlib.Path(receipt["vibe_home"]).stat().st_mode & 0o077, 0)
        latest = json.loads(
            (self.state / "caddy-wave" / "receipts" / "latest.json").read_text()
        )
        self.assertEqual(latest["session"]["session_id"], SESSION_ID)
        self.assertEqual(latest["argv"][1], "--prompt=<redacted:18 bytes>")
        argv = self.read_args()
        self.assertNotIn("--auto-approve", argv)
        self.assertIn("--prompt=do the scoped task", argv)

    def test_failure_exit_is_reported_honestly(self):
        self.write_task_env()
        result = self.base_start("--capture", extra_env={"FAKE_VIBE_EXIT": "7"})
        self.assertEqual(result.returncode, 7)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "error")
        self.assertEqual(receipt["exit_code"], 7)

    def test_resume_reuses_latest_native_session(self):
        self.write_task_env()
        first = self.base_start("--capture")
        self.assertEqual(first.returncode, 0, first.stderr)
        resumed = self.run_cli(
            "resume", "--task", "caddy-wave", "--prompt", "continue",
            "--vibe-binary", str(self.fake_vibe), "--capture",
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
        receipt = json.loads(resumed.stdout)
        self.assertEqual(receipt["resume_from"], SESSION_ID)
        argv = self.read_args()
        self.assertIn("--resume", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], SESSION_ID)
        self.assertEqual(receipt["session"]["session_id"], SESSION_ID)

    def test_peer_start_delegates_to_generic_agent_peer(self):
        self.write_task_env()
        result = self.run_cli(
            "peer-start",
            "--herdr-session", "peer-lab",
            "--agent-name", "vibe-builder",
            "--peer-id", "host.vibe.vibe-builder",
            "--accept-from", "host.claude.coordinator",
            "--task", "caddy-wave",
            "--cwd", str(self.checkout),
            "--model", "mistral-medium-3.5",
            "--prompt", "do the scoped task",
            "--agent-peer-binary", str(self.fake_agent_peer),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        argv = self.peer_args_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(argv[0], "peer-start")
        self.assertIn("--peer-id", argv)
        self.assertIn("host.vibe.vibe-builder", argv)
        self.assertIn("--", argv)
        inner = argv[argv.index("--") + 1:]
        self.assertTrue(inner[0].endswith("vibe-peer"))
        self.assertEqual(inner[1], "start")
        self.assertNotIn("opencode", " ".join(inner).lower())

    def test_agent_peer_recognises_the_vibe_herdr_kind(self):
        module = runpy.run_path(str(AGENT_PEER), run_name="agent_peer_vibe_kind")
        kinds = module["HERDR_AGENT_KINDS"]
        self.assertEqual(kinds["vibe"], "vibe")
        self.assertEqual(kinds["vibe-peer"], "vibe")
        self.assertEqual(module["herdr_agent_kind"]("/opt/bin/vibe-peer"), "vibe")


if __name__ == "__main__":
    unittest.main(verbosity=2)
