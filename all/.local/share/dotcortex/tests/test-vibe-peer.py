"""Offline regression tests for the native Vibe peer launcher."""

import json
import os
import pathlib
import runpy
import subprocess
import sys
import tempfile
import unittest


CLI = pathlib.Path(__file__).resolve().parents[3] / "bin" / "vibe-peer"
REPO = pathlib.Path(__file__).resolve().parents[5]
AGENT_PEER = REPO / "all" / ".local" / "bin" / "agent-peer"
SESSION_ID = "11111111-2222-3333-4444-555555555555"

FAKE_VIBE = """#!/bin/sh
set -eu
printf '%s\\n' "$@" > "$FAKE_VIBE_ARGS"
{
  printf 'VIBE_HOME=%s\\n' "$VIBE_HOME"
  printf 'MISTRAL_API_KEY=%s\\n' "${MISTRAL_API_KEY-}"
  printf 'MISTRAL_VIBE_API_KEY=%s\n' "${MISTRAL_VIBE_API_KEY-}"
  printf 'DBUS_SESSION_BUS_ADDRESS=%s\n' "${DBUS_SESSION_BUS_ADDRESS-<unset>}"
  printf 'VIBE_ACTIVE_MODEL=%s\\n' "${VIBE_ACTIVE_MODEL-<unset>}"
} > "$FAKE_VIBE_ENV"
if [ "${FAKE_VIBE_SLEEP:-0}" != "0" ]; then
  sleep "$FAKE_VIBE_SLEEP"
fi
if [ "${FAKE_VIBE_NO_SESSION:-0}" != "1" ]; then
  root="${VIBE_HOME}/logs/session/unified/11111111-2222-3333-4444-555555555555"
  mkdir -p "$root"
  if [ "${FAKE_VIBE_CONFIG_NULL:-0}" = "1" ]; then
    cfg="null"
  else
    cfg='{"active_model":"'"${FAKE_VIBE_MODEL:-mistral-medium-3.5}"'"}' 
  fi
  printf '{"session_id":"11111111-2222-3333-4444-555555555555","config":%s,"environment":{"working_directory":"%s"},"origin_directory":"%s"}\n' "$cfg" "$PWD" "$PWD" > "$root/meta.json"
fi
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
        self.env_file = self.root / "vibe-env"
        self.peer_args_file = self.root / "peer-args"
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "VIBE_PEER_STATE_DIR": str(self.state),
            "MISTRAL_VIBE_API_KEY": "subscription-fixture",
            "MISTRAL_API_KEY": "studio-fixture-must-not-win",
            "VIBE_ACTIVE_MODEL": "inherited-wrong-model",
            "FAKE_VIBE_ARGS": str(self.args_file),
            "FAKE_VIBE_ENV": str(self.env_file),
            "FAKE_AGENT_PEER_ARGS": str(self.peer_args_file),
            "FAKE_VIBE_EXIT": "0",
            "FAKE_VIBE_NO_SESSION": "0",
        }

    def run_cli(self, *argv, extra_env=None):
        environment = dict(self.env)
        for key, value in (extra_env or {}).items():
            if value is None:
                environment.pop(key, None)
            else:
                environment[key] = value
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

    def child_env(self):
        values = {}
        for line in self.env_file.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            values[key] = value
        return values

    def read_args(self):
        return self.args_file.read_text(encoding="utf-8").splitlines()

    def test_dry_run_pins_model_and_bounded_approval(self):
        result = self.base_start("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        argv = payload["argv"]
        self.assertEqual(argv[argv.index("--agent") + 1], "ask")
        self.assertNotIn("--auto-approve", argv)
        self.assertNotIn("--yolo", argv)
        self.assertTrue(payload["vibe_home"].startswith(str(self.state)))
        self.assertEqual(
            payload["auth_source"], "subscription-env:MISTRAL_VIBE_API_KEY"
        )
        config = pathlib.Path(payload["vibe_home"]) / "config.toml"
        text = config.read_text()
        self.assertIn('active_model = "mistral-medium-3.5"', text)
        self.assertIn('default_agent = "ask"', text)
        self.assertNotIn("do the scoped task", result.stdout)

    def keyring_env(self, dbus="unix:path=/tmp/fake-session-bus"):
        path = self.root / "keyring.env"
        path.write_text(
            f"DBUS_SESSION_BUS_ADDRESS={dbus}\n"
            "MISTRAL_API_KEY=studio-fixture-must-not-import\n"
            "RANDOM_SETTING=must-not-import\n"
        )
        return path

    def test_keyring_selector_exports_no_api_key(self):
        dry = self.base_start(
            "--dry-run", "--subscription-source", "keyring",
            extra_env={"MISTRAL_VIBE_API_KEY": None},
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(
            json.loads(dry.stdout)["auth_source"], "subscription-keyring"
        )
        result = self.base_start(
            "--capture", "--subscription-source", "keyring",
            "--keyring-env-file", str(self.keyring_env()),
            extra_env={"MISTRAL_VIBE_API_KEY": None},
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        child = self.child_env()
        self.assertEqual(child["MISTRAL_API_KEY"], "")
        self.assertEqual(child["MISTRAL_VIBE_API_KEY"], "")
        self.assertEqual(
            child["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/tmp/fake-session-bus"
        )
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["auth_source"], "subscription-keyring")
        self.assertNotIn("studio-fixture", result.stdout)

    def test_keyring_native_failure_stays_honest(self):
        result = self.base_start(
            "--capture", "--subscription-source", "keyring",
            extra_env={
                "MISTRAL_VIBE_API_KEY": None,
                "FAKE_VIBE_EXIT": "7",
                "FAKE_VIBE_NO_SESSION": "1",
            },
        )
        self.assertEqual(result.returncode, 7)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "error")
        self.assertFalse(receipt["model_verified"])
        self.assertIsNone(receipt["session"])

    def test_keyring_resume_uses_recorded_source(self):
        first = self.base_start(
            "--capture", "--subscription-source", "keyring",
            extra_env={"MISTRAL_VIBE_API_KEY": None},
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        resumed = self.run_cli(
            "resume", "--task", "caddy-wave", "--prompt", "continue",
            "--vibe-binary", str(self.fake_vibe), "--capture",
            extra_env={"MISTRAL_VIBE_API_KEY": None},
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
        self.assertEqual(
            json.loads(resumed.stdout)["auth_source"], "subscription-keyring"
        )

    def test_keyring_env_file_rejects_missing_bus_address(self):
        path = self.root / "no-bus.env"
        path.write_text("MISTRAL_API_KEY=studio-fixture\n")
        result = self.base_start(
            "--dry-run", "--subscription-source", "keyring",
            "--keyring-env-file", str(path),
            extra_env={"MISTRAL_VIBE_API_KEY": None},
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("DBUS_SESSION_BUS_ADDRESS", result.stderr)

    def test_missing_subscription_source_is_refused(self):
        result = self.base_start(
            "--dry-run", extra_env={"MISTRAL_VIBE_API_KEY": None}
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("subscription source env", result.stderr)
        self.assertFalse((self.state / "caddy-wave" / "receipts").exists())

    def test_task_dotenv_cannot_outrank_subscription_source(self):
        home = self.state / "caddy-wave" / "vibe-home"
        home.mkdir(parents=True)
        (home / ".env").write_text("MISTRAL_API_KEY=studio-fixture\n")
        result = self.base_start("--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("outrank the selected subscription source", result.stderr)

    def test_subscription_env_mapping_beats_inherited_studio_key(self):
        result = self.base_start("--capture")
        self.assertEqual(result.returncode, 0, result.stderr)
        child = self.child_env()
        self.assertEqual(child["MISTRAL_API_KEY"], "subscription-fixture")
        self.assertEqual(child["VIBE_ACTIVE_MODEL"], "<unset>")
        receipt = json.loads(result.stdout)
        self.assertNotIn("subscription-fixture", result.stdout)
        self.assertNotIn("studio-fixture", result.stdout)
        self.assertEqual(
            receipt["auth_source"], "subscription-env:MISTRAL_VIBE_API_KEY"
        )

    def test_managed_config_repins_requested_model(self):
        home = self.state / "caddy-wave" / "vibe-home"
        home.mkdir(parents=True)
        (home / "config.toml").write_text(
            '# Managed by vibe-peer: explicit native model pin.\nactive_model = "old-model"\n'
        )
        result = self.base_start("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = (home / "config.toml").read_text()
        self.assertIn('active_model = "mistral-medium-3.5"', text)
        self.assertNotIn("old-model", text)

    def test_unmanaged_config_is_refused(self):
        home = self.state / "caddy-wave" / "vibe-home"
        home.mkdir(parents=True)
        (home / "config.toml").write_text('active_model = "other"\n')
        result = self.base_start("--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("not managed by vibe-peer", result.stderr)

    def test_task_identity_and_paths_are_validated(self):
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

    def test_peer_id_uses_generic_slash_contract(self):
        accepted = self.base_start(
            "--dry-run", "--peer-id", "kikin/vibe/vibe-builder"
        )
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        dotted = self.base_start(
            "--dry-run", "--peer-id", "kikin.vibe.vibe-builder"
        )
        self.assertEqual(dotted.returncode, 2)
        self.assertIn("<host>/<provider>/<identity>", dotted.stderr)
        wrong_provider = self.base_start(
            "--dry-run", "--peer-id", "kikin/opencode/vibe-builder"
        )
        self.assertEqual(wrong_provider.returncode, 2)
        self.assertIn("provider must be 'vibe'", wrong_provider.stderr)
        wrong_identity = self.base_start(
            "--dry-run", "--peer-id", "kikin/vibe/someone-else"
        )
        self.assertEqual(wrong_identity.returncode, 2)
        self.assertIn("identity must match", wrong_identity.stderr)

    def test_global_vibe_home_is_refused(self):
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
        result = self.base_start("--capture")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(receipt["exit_code"], 0)
        self.assertEqual(receipt["session"]["session_id"], SESSION_ID)
        self.assertTrue(pathlib.Path(receipt["stdout_path"]).is_file())
        self.assertEqual(receipt["capture_limit_bytes"], 4194304)
        self.assertEqual(receipt["stdout_truncated"], False)
        self.assertEqual(
            pathlib.Path(receipt["vibe_home"]).stat().st_mode & 0o077, 0
        )
        latest = json.loads(
            (self.state / "caddy-wave" / "receipts" / "latest.json").read_text()
        )
        self.assertEqual(latest["argv"][1], "--prompt=<redacted:18 bytes>")
        argv = self.read_args()
        self.assertNotIn("--auto-approve", argv)
        self.assertIn("--prompt=do the scoped task", argv)

    def test_each_run_gets_fresh_bounded_capture_files(self):
        first = json.loads(self.base_start("--capture").stdout)
        second = json.loads(self.base_start("--capture").stdout)
        self.assertNotEqual(first["stdout_path"], second["stdout_path"])
        self.assertNotEqual(
            pathlib.Path(first["stdout_path"]).parent,
            pathlib.Path(second["stdout_path"]).parent,
        )
        self.assertEqual(first["capture_limit_bytes"], 4194304)

    def test_helmastra_requires_managed_handback(self):
        result = self.run_cli("start", "--identity", "ha-test", "--task", "ha-sample",
                              "--cwd", str(self.checkout), "--model", "glm-5-3",
                              "--prompt", "sample")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("managed peer-start", result.stderr + result.stdout)

    def test_generation_evidence(self):
        import hashlib
        read = runpy.run_path(str(CLI))["session_inventory"]
        d = self.home / "logs/session/unified" / SESSION_ID
        g = "0000000000000001"
        root = d / "generations" / g
        root.mkdir(parents=True)
        def put(path, data):
            raw = json.dumps(data).encode()
            path.write_bytes(raw + b"\n")
            return hashlib.sha256(raw).hexdigest()
        put(d / "meta.json", {"session_id": SESSION_ID})
        state = root / "runtime-state.json"
        h = put(state, {"session_metadata": {"active_model": "glm-5-3"}})
        m = put(root / "manifest.json", {"generation": g, "session_id": SESSION_ID,
                                        "runtime_state": {"sha256": h}})
        pointer = {"generation": g, "session_id": SESSION_ID, "manifest_sha256": m}
        put(d / "CURRENT", pointer)
        self.assertEqual(read(self.home)[SESSION_ID]["_active_model"], "glm-5-3")
        put(d / "CURRENT", dict(pointer, session_id="wrong"))
        self.assertIsNone(read(self.home)[SESSION_ID]["_active_model"])
        put(d / "CURRENT", pointer)
        put(state, {"session_metadata": {"active_model": "other"}})
        self.assertIsNone(read(self.home)[SESSION_ID]["_active_model"])

    def test_silent_native_model_fallback_fails_the_receipt(self):
        result = self.base_start(
            "--capture", extra_env={"FAKE_VIBE_MODEL": "mistral-medium-3.5-other"}
        )
        self.assertEqual(result.returncode, 3)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "model-mismatch")
        self.assertFalse(receipt["model_verified"])
        self.assertEqual(receipt["observed_model"], "mistral-medium-3.5-other")

    def test_missing_config_witness_is_not_verified_success(self):
        result = self.base_start(
            "--capture", extra_env={"FAKE_VIBE_CONFIG_NULL": "1"}
        )
        self.assertEqual(result.returncode, 3)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "model-unverified")
        self.assertFalse(receipt["model_verified"])
        self.assertIsNone(receipt["session"]["active_model"])
        self.assertEqual(receipt["session"]["cwd"], str(self.root))

    def test_timeout_records_receipt_in_both_launch_modes(self):
        for extra in ((), ("--capture",)):
            result = self.base_start(
                "--timeout", "0.2", *extra,
                extra_env={"FAKE_VIBE_SLEEP": "5"},
            )
            self.assertEqual(result.returncode, 124, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["status"], "timeout")
            self.assertEqual(receipt["exit_code"], 124)
            self.assertTrue(receipt["finished_at"])
            self.assertTrue(receipt["started_at"])

    def test_failed_launch_does_not_claim_an_old_session(self):
        home = self.state / "caddy-wave" / "vibe-home"
        stale = home / "logs" / "session" / "unified" / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        stale.mkdir(parents=True)
        meta = stale / "meta.json"
        meta.write_text('{"session_id":"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}\n')
        os.utime(meta, (1, 1))
        result = self.base_start(
            "--capture",
            extra_env={"FAKE_VIBE_EXIT": "7", "FAKE_VIBE_NO_SESSION": "1"},
        )
        self.assertEqual(result.returncode, 7)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["status"], "error")
        self.assertIsNone(receipt["session"])

    def test_resume_reuses_session_and_rejects_incompatible_identity(self):
        first = self.base_start("--capture")
        self.assertEqual(first.returncode, 0, first.stderr)
        resumed = self.run_cli(
            "resume", "--task", "caddy-wave", "--prompt", "continue",
            "--vibe-binary", str(self.fake_vibe), "--capture",
        )
        self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
        receipt = json.loads(resumed.stdout)
        self.assertEqual(receipt["resume_from"], SESSION_ID)
        self.assertEqual(receipt["session"]["session_id"], SESSION_ID)
        argv = self.read_args()
        self.assertEqual(argv[argv.index("--resume") + 1], SESSION_ID)
        wrong_model = self.run_cli(
            "resume", "--task", "caddy-wave", "--prompt", "continue",
            "--model", "another-model", "--vibe-binary", str(self.fake_vibe),
        )
        self.assertEqual(wrong_model.returncode, 2)
        self.assertIn("model must match", wrong_model.stderr)
        wrong_cwd = self.run_cli(
            "resume", "--task", "caddy-wave", "--prompt", "continue",
            "--cwd", str(self.root), "--vibe-binary", str(self.fake_vibe),
        )
        self.assertEqual(wrong_cwd.returncode, 2)
        self.assertIn("cwd must match", wrong_cwd.stderr)

    def test_peer_start_delegates_and_propagates_envelope(self):
        result = self.run_cli(
            "peer-start",
            "--herdr-session", "peer-lab",
            "--agent-name", "vibe-builder",
            "--peer-id", "kikin/vibe/vibe-builder",
            "--accept-from", "kikin/claude/coordinator",
            "--task", "caddy-wave",
            "--cwd", str(self.checkout),
            "--model", "mistral-medium-3.5",
            "--prompt", "do the scoped task",
            "--timeout", "42",
            "--subscription-source", "keyring",
            "--keyring-env-file", str(self.keyring_env()),
            "--agent-peer-binary", str(self.fake_agent_peer),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        argv = self.peer_args_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(argv[0], "peer-start")
        self.assertIn("kikin/vibe/vibe-builder", argv)
        inner = argv[argv.index("--") + 1:]
        self.assertTrue(inner[0].endswith("vibe-peer"))
        self.assertEqual(inner[1], "start")
        self.assertEqual(
            inner[inner.index("--peer-id") + 1], "kikin/vibe/vibe-builder"
        )
        self.assertEqual(inner[inner.index("--timeout") + 1], "42")
        self.assertEqual(
            inner[inner.index("--subscription-env") + 1], "MISTRAL_VIBE_API_KEY"
        )
        self.assertEqual(
            inner[inner.index("--subscription-source") + 1], "keyring"
        )
        self.assertTrue(
            inner[inner.index("--keyring-env-file") + 1].endswith("keyring.env")
        )
        self.assertNotIn("opencode", " ".join(inner).lower())

    def test_agent_peer_recognises_the_vibe_herdr_kind(self):
        module = runpy.run_path(str(AGENT_PEER), run_name="agent_peer_vibe_kind")
        kinds = module["HERDR_AGENT_KINDS"]
        self.assertEqual(kinds["vibe"], "vibe")
        self.assertEqual(kinds["vibe-peer"], "vibe")
        self.assertEqual(module["herdr_agent_kind"]("/opt/bin/vibe-peer"), "vibe")


if __name__ == "__main__":
    unittest.main(verbosity=2)
