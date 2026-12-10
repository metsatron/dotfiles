"""Exercise the actual managed dispatcher, child supervisor, inbox and review CLI."""

from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[5]
PEER = ROOT / "all/.local/bin/agent-peer"
MAIL = PEER.with_name("mailcortex")
HOST = "fixture"
WORKER = "fixture/codex/worker"
COORDINATOR = "fixture/codex/coordinator"
FALLBACK = "fixture/codex/fallback"

FAKE_HERDR = """#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
root = pathlib.Path(os.environ["FIXTURE_HOME"])
argv = sys.argv[1:]
with (root / "herdr.log").open("a") as log:
    log.write(json.dumps(argv) + "\\n")
if argv[-2:] == ["api", "snapshot"]:
    agents = [] if os.environ.get("FIXTURE_NO_AGENTS") else [
        {"name": "worker", "agent": "codex", "terminal_id": "t-worker",
         "pane_id": "p-worker", "agent_status": "done"}]
    print(json.dumps({"agents": agents}))
elif argv[2:4] == ["workspace", "create"]:
    if os.environ.get("FIXTURE_MODE") == "workspace_failure":
        sys.exit(1)
    print(json.dumps({"result": {"workspace": {"workspace_id": "ws"}}}))
elif argv[2:4] == ["agent", "start"]:
    if os.environ.get("FIXTURE_MODE") != "missing_runner":
        proc = subprocess.Popen(argv[argv.index("--") + 1:],
            cwd=argv[argv.index("--cwd") + 1], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        (root / "wrapper.pid").write_text(str(proc.pid))
    print("started")
elif argv[2:5] == ["pane", "close", "p-worker"]:
    print("closed")
else:
    sys.exit(2)
"""

FAKE_CHILD = """#!/usr/bin/env python3
import os, pathlib, subprocess, sys, time
root = pathlib.Path(os.environ["FIXTURE_HOME"])
(root / "child-started").write_text(str(os.getpid()))
if os.environ.get("FIXTURE_MODE") in ("sleep", "interrupt"):
    time.sleep(30)
if os.environ.get("FIXTURE_MODE") == "error":
    print("fixture provider refused", file=sys.stderr)
    sys.exit(7)
if os.environ.get("FIXTURE_MODE") == "write":
    pathlib.Path("fixture.txt").write_text("fixture write\\n")
    subprocess.run(["git", "add", "--", "fixture.txt"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture candidate", "--", "fixture.txt"], check=True)
print("fixture success")
"""


class ManagedHandback(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="peer-handback.")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.state = self.root / "state"
        self.registry = self.root / "registry.json"
        self.trust = self.root / "trust.json"
        self.herdr = self.root / "herdr"
        self.child = self.root / "codex"
        for path, content in ((self.herdr, FAKE_HERDR), (self.child, FAKE_CHILD)):
            path.write_text(content)
            path.chmod(0o700)
        self.env = {
            **os.environ, "FIXTURE_HOME": str(self.root), "AGENT_PEER_STATE_DIR": str(self.state),
            "AGENT_PEER_REGISTRY_FILE": str(self.registry),
            "AGENT_PEER_COORDINATOR_TRUST_FILE": str(self.trust),
            "AGENT_PEER_HERDR_BIN": str(self.herdr), "AGENT_PEER_HERDR_STYLE": "cwd",
            "AGENT_PEER_HERDR_PROMPT": "pane-run", "XDG_RUNTIME_DIR": str(self.root / "runtime"),
        }
        self.attempt_id = str(uuid.uuid4())
        self.call("init", "--host-id", HOST)
        for recipient in (COORDINATOR, FALLBACK):
            self.call("endpoint-set", recipient, "--herdr-session", "unused",
                      "--herdr-target", "unused", "--repo-root", str(self.root),
                      "--accept-from", WORKER, "--delivery", "store")
        workspace = {"repo": "fixture", "repo_root": str(self.root), "checkout_id": "fixture:notify"}
        self.contract = {
            "schema": "dotcortex.peer-followthrough.v1", "task_id": "fixture",
            "attempt_id": self.attempt_id, "coordinator": COORDINATOR,
            "reviewer": COORDINATOR, "fallback": FALLBACK,
            "working_directory": str(self.root), "repo": "fixture",
            "checkout_id": "fixture:checkout", "lease_id": None, "access": "read",
            "notification": {COORDINATOR: workspace, FALLBACK: workspace},
            "time_bounds": {"max_turns": 1, "max_seconds": 5},
            "progress_deadline_seconds": 4, "review_deadline_seconds": 60,
            "handoff": {
                "schema_version": "1.0", "id": "fixture", "scope": "fixture",
                "working_directory": str(self.root), "goal": "prove the fake child ran",
                "constraints": {"read_only": True, "allow_git": "none",
                                "allowed_paths": {"read": ["readme"], "write": []},
                                "forbidden_paths": ["LOGS/"]},
                "steps": ["run fixture"], "deliverables": ["receipt"], "stop_conditions": ["exit"],
            },
        }

    def call(self, *args, expected=0, more_env=None):
        result = subprocess.run(
            [sys.executable, str(PEER), *args],
            env={**self.env, **(more_env or {})}, capture_output=True, text=True, timeout=12,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def start(self, *, include_contract=True, expected=0, more_env=None):
        path = self.root / "dispatch.json"
        path.write_text(json.dumps(self.contract))
        args = ["peer-start", "--herdr-session", "fixture-lab", "--agent-name", "worker",
                "--cwd", self.contract["working_directory"], "--peer-id", WORKER, "--accept-from", COORDINATOR]
        if include_contract:
            args.extend(["--dispatch-contract", str(path)])
        return self.call(*args, "--", str(self.child), "exec", "fixture input",
                         expected=expected, more_env=more_env)

    def until(self, predicate):
        limit = time.monotonic() + 8
        while time.monotonic() < limit:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("fixture condition was not observed")

    def terminal(self):
        path = self.state / "managed" / self.attempt_id / "attempt.json"
        self.until(lambda: path.exists() and json.loads(path.read_text())["phase"] == "terminal")
        return self.call("managed-show", self.attempt_id)

    def trust_fixture(self, source=COORDINATOR):
        key = self.root / "fixture.key"
        key.write_bytes(b"fixture-only-key-never-used-for-real-authority")
        key.chmod(0o600)
        checkout = Path(self.contract["working_directory"])
        identity = checkout.stat()
        grant = {
            "source": source, "destination": COORDINATOR, "repo": "fixture",
            "repo_root": str(checkout), "checkout_id": "fixture:checkout",
            "root_identity": {"device": identity.st_dev, "inode": identity.st_ino},
            "capabilities": ["peerReview"], "secret_file": str(key),
        }
        self.trust.write_text(json.dumps({"schema": "dotcortex.coordinator-trust.v1",
                                        "coordinator_keys": {}, "review_keys": {"fixture": grant}}))
        self.trust.chmod(0o600)

    def sign(self, row, action="decide", decision="accept", expected=0):
        bind = row["review_binding"]
        args = ["review-sign", self.attempt_id, "--key-id", "fixture", "--action", action,
                "--terminal-sha256", bind["terminal_sha256"], "--evidence-sha256", bind["evidence_sha256"]]
        if decision:
            args.extend(["--decision", decision])
        if bind["candidate_commit"]:
            args.extend(["--candidate-commit", bind["candidate_commit"]])
        return self.call(*args, expected=expected)

    def review(self, proof, expected=0):
        path = self.root / "proof.json"
        path.write_text(json.dumps(proof))
        return self.call("review-receive", str(path), expected=expected)

    def test_rejects_missing_invalid_and_pane_launch_before_herdr(self):
        args = ("--herdr-session", "fixture-lab", "--agent-name", "worker",
                "--cwd", str(self.root), "--", str(self.child), "exec", "fixture input")
        self.assertIn("requires --peer-id", self.call("peer-start", *args, expected=1)["error"])
        self.assertIn("limited to the default session", self.call("operator-peer-start", *args,
                                                                  expected=1)["error"])
        self.assertIn("dispatch contract", self.start(include_contract=False, expected=1)["error"])
        self.assertIn("argv-preserving", self.start(expected=1,
                      more_env={"AGENT_PEER_HERDR_STYLE": "pane"})["error"])
        self.contract.pop("progress_deadline_seconds")
        self.assertIn("dispatch contract", self.start(expected=1)["error"])
        self.assertFalse((self.root / "herdr.log").exists())
        self.assertFalse((self.root / "child-started").exists())

    def test_terminal_and_signed_review_gate_with_exact_transport(self):
        self.start()
        row = self.terminal()
        self.assertTrue((self.root / "child-started").exists())
        self.assertEqual(row["terminal"]["status"], "success")
        self.assertEqual(row["review"]["state"], "pending")
        self.assertEqual(row["notices"]["primary"]["state"], "pending")
        notice_id = row["notices"]["primary"]["id"]
        self.assertEqual(self.call("inbox")["records"], [])
        self.assertIn("signed review", self.call("complete", WORKER, expected=1)["error"])
        self.assertIn("signed review", self.call("retire", WORKER, expected=1)["error"])
        self.assertIn("already reserved", self.start(expected=1)["error"])
        self.call("managed-sweep")
        self.call("managed-sweep")
        self.assertEqual([x["message_id"] for x in self.call("inbox")["records"]], [notice_id])
        self.assertEqual(self.call("show", notice_id)["record"]["state"], "stored")
        self.assertIn("signed review", self.call("complete", WORKER, expected=1)["error"])

        self.trust_fixture(WORKER)
        self.assertIn("scope", self.sign(row, expected=1)["error"])
        self.trust_fixture()
        claim = self.sign(row, action="claim", decision=None)
        self.assertEqual(self.review(claim)["state"], "claimed")
        self.assertIn("signed review", self.call("complete", WORKER, expected=1)["error"])
        decision = self.sign(row)
        for field in ("task_id", "attempt_id", "candidate_commit", "evidence_sha256", "mac"):
            forged = {**decision, field: "different"}
            self.assertIn("error", self.review(forged, expected=1))
        self.assertEqual(self.review(decision)["state"], "decided")
        self.assertTrue(self.review(decision)["duplicate"])
        self.assertEqual(self.call("complete", WORKER)["tracking"], "managed")
        self.assertEqual(self.call("retire", WORKER)["state"], "retired")
        self.assertNotIn("send-keys", (self.root / "herdr.log").read_text())

    def test_record_only_retires_a_completed_worker_without_a_herdr_agent(self):
        self.start()
        row = self.terminal()
        self.env["FIXTURE_NO_AGENTS"] = "1"
        log = self.root / "herdr.log"
        launch_calls = log.read_bytes()
        retire = ("retire", WORKER, "--record-only")
        self.assertIn("signed review", self.call(*retire, expected=1)["error"])
        self.assertEqual(log.read_bytes(), launch_calls)

        self.trust_fixture()
        self.review(self.sign(row))
        self.assertIn("completion", self.call(*retire, expected=1)["error"])
        self.call("complete", WORKER)
        self.assertEqual(log.read_bytes(), launch_calls)
        ready_registry = self.registry.read_text()
        registry = json.loads(ready_registry)
        lifecycle = registry["endpoints"][WORKER]["lifecycle"]
        lifecycle["review_sha256"] = "0" * 64
        self.registry.write_text(json.dumps(registry))
        self.assertIn("current review decision", self.call(*retire, expected=1)["error"])
        self.registry.write_text(ready_registry)

        lease = self.call("lease-acquire", "--scope", "checkout-write", "--checkout-id",
                          "fixture:checkout", "--holder", COORDINATOR)
        self.assertIn("active checkout", self.call(*retire, expected=1)["error"])
        self.call("lease-release", lease["lease_id"])

        message_id = str(uuid.uuid4())
        outbox = self.state / "outbox"
        outbox.mkdir(exist_ok=True)
        traffic = outbox / f"{message_id}.json"
        traffic.write_text(json.dumps({
            "schema": "dotcortex.peer-ledger.v1", "message_id": message_id, "state": "failed",
            "envelope": {"from": {"peer_id": WORKER}, "to": {"peer_id": COORDINATOR},
                         "workspace": {"checkout_id": "fixture:checkout"}},
        }))
        self.assertIn("outbound message", self.call(*retire, expected=1)["error"])
        traffic.unlink()
        self.assertEqual(log.read_bytes(), launch_calls)

        self.assertIn("resolved to 0 agents", self.call("retire", WORKER, expected=1)["error"])
        retirement_calls = log.read_bytes()
        self.assertIn(b'"api", "snapshot"', retirement_calls[len(launch_calls):])
        retired = self.call(*retire)
        self.assertEqual(retired["state"], "retired")
        self.assertEqual(retired["attempt_id"], self.attempt_id)
        self.assertEqual(retired["disposition"], "accept")
        self.assertEqual(retired["retirement_mode"], "record-only")
        self.assertEqual(retired["physical_resources"], "untouched")
        self.assertEqual(log.read_bytes(), retirement_calls)
        endpoint = json.loads(self.registry.read_text())["endpoints"][WORKER]["lifecycle"]
        self.assertEqual(endpoint["retirement_mode"], "record-only")
        self.assertEqual(endpoint["physical_resources"], "untouched")
        tombstone = self.state / "tombstones" / "fixture__codex__worker.json"
        self.assertEqual(json.loads(tombstone.read_text()), retired)

    def test_record_only_requires_a_managed_worker_and_can_record_a_reviewed_failure(self):
        registry = json.loads(self.registry.read_text())
        legacy = "fixture/codex/legacy"
        registry["endpoints"][legacy] = {
            "herdr_session": "fixture-lab", "herdr_target": "legacy",
            "lifecycle": {"kind": "agent-peer-ephemeral-v1", "pane_id": "p-legacy",
                          "terminal_id": "t-legacy"},
        }
        self.registry.write_text(json.dumps(registry))
        self.assertIn("requires a managed worker",
                      self.call("retire", legacy, "--record-only", expected=1)["error"])
        self.assertFalse((self.root / "herdr.log").exists())

        self.start(more_env={"FIXTURE_MODE": "error"})
        row = self.terminal()
        self.trust_fixture()
        self.review(self.sign(row, decision="reject"))
        self.env["FIXTURE_NO_AGENTS"] = "1"
        log = self.root / "herdr.log"
        launch_calls = log.read_bytes()
        self.assertIn("accepted review", self.call("retire", WORKER, "--record-only",
                                                   expected=1)["error"])
        retired = self.call("retire", WORKER, "--record-only", "--reviewed-terminal")
        self.assertEqual((retired["state"], retired["disposition"], retired["terminal_status"]),
                         ("retired", "reject", "error"))
        self.assertIsNone(retired["completed_at"])
        self.assertEqual(retired["physical_resources"], "untouched")
        self.assertEqual(log.read_bytes(), launch_calls)

    def test_provider_nonzero_preserves_bounded_evidence(self):
        self.start(more_env={"FIXTURE_MODE": "error"})
        row = self.terminal()
        self.assertEqual((row["terminal"]["status"], row["terminal"]["exit_code"]), ("error", 7))
        evidence = row["terminal"]["evidence"]["stderr"]
        self.assertGreater(evidence["stored_bytes"], 0)
        self.assertEqual(len(evidence["sha256"]), 64)
        self.assertIn("signed review", self.call("retire", WORKER, "--reviewed-terminal",
                                                 expected=1)["error"])
        self.trust_fixture()
        self.review(self.sign(row, decision="reject"))
        self.assertIn("accepted review", self.call("complete", WORKER, expected=1)["error"])
        self.assertIn("accepted review", self.call("retire", WORKER, expected=1)["error"])
        retired = self.call("retire", WORKER, "--reviewed-terminal")
        self.assertEqual((retired["state"], retired["disposition"], retired["terminal_status"]),
                         ("retired", "reject", "error"))
        self.assertIsNone(retired["completed_at"])

    def test_owning_linked_worktree_requires_live_exact_lease_and_records_candidate(self):
        origin = self.root / "origin"
        checkout = self.root / "worker-checkout"

        def git(cwd, *argv):
            return subprocess.run(
                ["git", "-C", str(cwd), *argv], env=self.env, check=True, capture_output=True,
                text=True, timeout=15,
            ).stdout.strip()

        git(self.root, "init", "-q", "-b", "main", str(origin))
        git(origin, "config", "user.name", "Fixture Worker")
        git(origin, "config", "user.email", "fixture@example.invalid")
        git(origin, "commit", "-q", "--allow-empty", "-m", "fixture base")
        git(origin, "worktree", "add", "-q", "-b", "fixture-builder", str(checkout))
        before = git(checkout, "rev-parse", "HEAD")
        self.contract.update(access="write", working_directory=str(checkout), lease_id=str(uuid.uuid4()))
        self.contract["handoff"]["working_directory"] = str(checkout)
        self.contract["handoff"]["constraints"].update(
            read_only=False, allow_git="commit_via_skill",
            allowed_paths={"read": [], "write": ["fixture.txt"]},
        )
        self.assertIn("no active local checkout-write lease", self.start(expected=1)["error"])
        lease = self.call("lease-acquire", "--scope", "checkout-write",
                          "--checkout-id", "fixture:checkout", "--holder", WORKER)
        self.assertIn("lease ID does not match", self.start(expected=1)["error"])
        self.contract["lease_id"] = lease["lease_id"]
        git(checkout, "checkout", "-q", "--detach")
        self.assertIn("exact Git identity", self.start(expected=1)["error"])
        self.assertFalse((self.root / "herdr.log").exists())

        git(checkout, "switch", "-q", "fixture-builder")
        self.start(more_env={"FIXTURE_MODE": "write"})
        row = self.terminal()
        self.assertEqual(row["terminal"]["status"], "success")
        self.assertEqual(row["base_commit"], before)
        self.assertEqual(row["terminal"]["candidate_commit"], git(checkout, "rev-parse", "HEAD"))
        self.assertNotEqual(row["terminal"]["candidate_commit"], before)
        self.assertEqual((checkout / "fixture.txt").read_text(), "fixture write\n")
        self.trust_fixture()
        signed = self.sign(row)
        self.assertIn("exact attempt", self.review({**signed, "candidate_commit": before}, expected=1)["error"])
        self.review(signed)
        self.assertIn("active checkout", self.call("complete", WORKER, expected=1)["error"])
        self.call("lease-release", lease["lease_id"])
        self.assertEqual(self.call("complete", WORKER)["tracking"], "managed")

    def test_timeout_records_review(self):
        self.contract["time_bounds"]["max_seconds"] = 1
        self.start(more_env={"FIXTURE_MODE": "sleep"})
        row = self.terminal()
        self.assertEqual(row["terminal"]["status"], "timeout")
        self.assertEqual(row["review"]["state"], "pending")

    def test_signal_records_review(self):
        self.start(more_env={"FIXTURE_MODE": "interrupt"})
        self.until(lambda: (self.root / "child-started").exists())
        os.kill(int((self.root / "wrapper.pid").read_text()), signal.SIGTERM)
        row = self.terminal()
        self.assertEqual(row["terminal"]["status"], "interrupted")
        self.assertEqual(row["terminal"]["signal"], signal.SIGTERM)

    def test_known_launch_failure_is_terminal(self):
        self.start(expected=1, more_env={"FIXTURE_MODE": "workspace_failure"})
        row = self.terminal()
        self.assertEqual(row["terminal"]["status"], "launch_failure")
        self.assertIsNone(row["terminal"]["exit_code"])
        self.assertEqual(row["review"]["state"], "pending")
        self.assertFalse((self.root / "child-started").exists())

    def test_unknown_launch_is_observable_and_never_counted_as_success(self):
        self.contract["progress_deadline_seconds"] = 1
        self.start(more_env={"FIXTURE_MODE": "missing_runner"})
        path = self.state / "managed" / self.attempt_id / "attempt.json"
        row = json.loads(path.read_text())
        row["reserved_at"] = time.time() - 2
        path.write_text(json.dumps(row))
        self.assertEqual(self.call("managed-sweep")[0]["state"], "orphan")
        unknown = self.call("managed-show", self.attempt_id)
        self.assertEqual(unknown["terminal"]["status"], "unknown")
        self.assertEqual(unknown["terminal"]["evidence"]["reason"], "launch_unconfirmed")
        self.assertIsNone(unknown["terminal"]["exit_code"])
        self.assertEqual(unknown["review"]["state"], "pending")
        self.assertEqual(unknown["notices"]["primary"]["state"], "stored")
        self.assertFalse((self.root / "child-started").exists())

    def test_wrapper_crash_yields_unknown_and_one_durable_review(self):
        self.start(more_env={"FIXTURE_MODE": "sleep"})
        self.until(lambda: (self.root / "child-started").exists())
        child_pid = int((self.root / "child-started").read_text())
        wrapper_pid = int((self.root / "wrapper.pid").read_text())
        try:
            os.kill(wrapper_pid, signal.SIGKILL)
            self.until(lambda: self.call("managed-sweep")[0]["state"] == "orphan")
            unknown = self.call("managed-show", self.attempt_id)
            self.assertEqual(unknown["terminal"]["status"], "unknown")
            self.assertEqual(unknown["terminal"]["evidence"]["reason"], "wrapper_generation_missing")
            self.assertIn("exact terminal", self.call("complete", WORKER, expected=1)["error"])
            self.assertIn("exact terminal", self.call("retire", WORKER, "--reviewed-terminal",
                                                       expected=1)["error"])
            self.assertIn("exact terminal", self.call("retire", WORKER, "--reviewed-terminal",
                                                       "--record-only", expected=1)["error"])
            os.kill(child_pid, 0)
            self.call("managed-sweep")
            self.assertEqual(len(self.call("inbox")["records"]), 1)
        finally:
            try:
                os.kill(child_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def test_live_overdue_progress_creates_attention_and_late_result_supersedes_it(self):
        self.contract["time_bounds"]["max_seconds"] = 20
        self.contract["progress_deadline_seconds"] = 1
        self.start(more_env={"FIXTURE_MODE": "sleep"})
        self.until(lambda: (self.root / "child-started").exists())
        wrapper_pid = int((self.root / "wrapper.pid").read_text())
        child_pid = int((self.root / "child-started").read_text())
        try:
            self.until(lambda: self.call("managed-sweep")[0]["state"] == "attention")
            attention = self.call("managed-show", self.attempt_id)
            terminal = attention["terminal"]
            self.assertEqual(terminal["status"], "unknown")
            self.assertEqual(terminal["evidence"]["reason"], "progress_checkpoint_overdue")
            self.call("managed-checkpoint", self.attempt_id, "--blocked", "awaiting_dependency")
            self.call("managed-sweep")
            pending = self.call("managed-show", self.attempt_id)
            self.assertEqual(pending["review"]["due_at"], attention["review"]["due_at"])
            self.assertEqual(len(self.call("inbox")["records"]), 1)
            path = self.state / "managed" / self.attempt_id / "attempt.json"
            pending.pop("review_binding")
            pending["review"]["due_at"] = time.time() - 1
            path.write_text(json.dumps(pending))
            self.call("managed-sweep")
            fallback_id = self.call("managed-show", self.attempt_id)["notices"]["fallback"]["id"]
            os.kill(wrapper_pid, 0)
            os.kill(child_pid, 0)
            os.kill(wrapper_pid, signal.SIGTERM)
            observed = self.terminal()
            self.assertEqual(observed["terminal"]["status"], "interrupted")
            self.assertEqual(observed["review"]["id"], attention["review"]["id"])
            self.assertNotEqual(observed["notices"]["primary"]["id"],
                                attention["notices"]["primary"]["id"])
            self.assertEqual(observed["orphan_observation"]["terminal"], terminal)
            self.assertEqual(observed["review"]["due_at"], pending["review"]["due_at"])
            self.assertEqual(observed["notices"]["fallback"]["id"], fallback_id)
            self.call("managed-sweep")
            self.assertEqual(len(self.call("inbox")["records"]), 3)
        finally:
            try:
                os.kill(wrapper_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def test_post_store_restart_and_one_fallback(self):
        self.start()
        row = self.terminal()
        self.call("managed-sweep")
        row = self.call("managed-show", self.attempt_id)
        primary = row["notices"]["primary"]["id"]
        path = self.state / "managed" / self.attempt_id / "attempt.json"
        row.pop("review_binding")
        row["notices"]["primary"]["state"] = "sending"
        row["review"]["due_at"] = time.time() - 1
        path.write_text(json.dumps(row))
        self.call("managed-sweep")
        self.call("managed-sweep")
        recovered = self.call("managed-show", self.attempt_id)
        self.assertEqual(recovered["notices"]["primary"]["id"], primary)
        self.assertEqual(recovered["notices"]["primary"]["state"], "stored")
        self.assertEqual(recovered["notices"]["fallback"]["state"], "stored")
        self.assertEqual(len(self.call("inbox")["records"]), 2)

    def prepare_mail(self, transport="herdr"):
        policy_path = self.root / "mail-policy.json"
        mail_root = self.root / "mail"
        mail_runtime = self.root / "mail-runtime"
        seat_registry = self.root / "mail-registry.json"
        seat_registry.write_text(json.dumps({"schema": "mailcortex.seats.v1", "host": HOST, "seats": {
            "coordinator": {"host": HOST, "transport": transport, "mailbox": "consorts/coordinator"}
        }}))
        seat_registry.chmod(0o600)
        policy_path.write_text(json.dumps({"schema": "dotcortex.peer-handback-mail.v1",
            "routes": {COORDINATOR: {"sender": "fixture@fixture.helm",
                                     "recipient": "coordinator@fixture.helm",
                                     "seat": "coordinator"}}}))
        policy_path.chmod(0o600)
        self.env.update(AGENT_PEER_HANDBACK_MAIL_ROUTES=str(policy_path), MAILCORTEX_ROOT=str(mail_root),
                        MAILCORTEX_RUNTIME=str(mail_runtime), MAILCORTEX_SEAT_REGISTRY=str(seat_registry))
        subprocess.run([sys.executable, str(MAIL), "provision", "coordinator@fixture.helm"],
                       env=self.env, check=True, capture_output=True, timeout=12)
        return mail_root / "consorts/coordinator/new"

    def test_real_maildir_notice_is_not_wake_and_uncertain_send_is_fenced(self):
        mailbox = self.prepare_mail()
        self.start()
        self.terminal()
        commands = [[sys.executable, str(PEER), "managed-sweep"]] * 2
        sweeps = [subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True) for argv in commands]
        for sweep in sweeps:
            stdout, stderr = sweep.communicate(timeout=15)
            self.assertEqual(sweep.returncode, 0, stdout + stderr)
        files = list(mailbox.iterdir())
        self.assertEqual(len(files), 1)
        message = BytesParser(policy=policy.default).parsebytes(files[0].read_bytes())
        row = self.call("managed-show", self.attempt_id)
        notice = row["notices"]["primary"]
        self.assertEqual(notice["mail_wake"]["state"], "stored")
        self.assertEqual(str(message["Message-ID"]), notice["mail_wake"]["message_id"])
        self.assertIn(notice["id"], str(message["Subject"]))
        self.assertNotIn("fixture input", message.get_content())
        self.assertNotIn("receipt", notice["mail_wake"])
        self.assertEqual(row["review"]["state"], "pending")

        # Produce a real formatted fixture receipt with the existing writer.
        # This confirms that the poll preserves the watcher's fields exactly.
        result = subprocess.run([sys.executable, "-c", """
import importlib.machinery
import importlib.util
import sys
loader = importlib.machinery.SourceFileLoader('fixture_mail', sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
mail = importlib.util.module_from_spec(spec)
loader.exec_module(mail)
mail.write_wake_receipt('coordinator', sys.argv[2], 'injected',
                        transport_ack='stored', native_accepted=False)
""", str(MAIL), str(message["Message-ID"])], env=self.env, capture_output=True, text=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.call("managed-sweep")
        row = self.call("managed-show", self.attempt_id)
        wake = row["notices"]["primary"]["mail_wake"]
        self.assertEqual(wake["receipt"]["wake_state"], "injected")
        self.assertFalse(wake["receipt"]["native_accepted"])

        # The Maildir rename happened, but our process could have died before
        # recording the MailCortex Message-ID. Recreate that observation gap.
        row.pop("review_binding")
        wake["state"] = "intent"
        wake.pop("message_id")
        wake.pop("receipt")
        path = self.state / "managed" / self.attempt_id / "attempt.json"
        path.write_text(json.dumps(row))
        self.assertEqual(self.call("managed-sweep")[0]["mail_wake"]["primary"], "uncertain")
        self.assertEqual(len(list(mailbox.iterdir())), 1)

    def test_native_seat_rejects_unsigned_mail_before_send(self):
        mailbox = self.prepare_mail("agent-peer-native")
        self.start()
        self.terminal()
        self.assertEqual(self.call("managed-sweep")[0]["mail_wake"]["primary"], "pending")
        row = self.call("managed-show", self.attempt_id)
        self.assertEqual(row["notices"]["primary"]["state"], "stored")
        self.assertIn("blocked", row["notices"]["primary"]["mail_wake"])
        self.assertEqual(list(mailbox.iterdir()), [])

    def test_route_removed_then_retry(self):
        self.start()
        self.terminal()
        original = json.loads(self.registry.read_text())
        altered = json.loads(self.registry.read_text())
        del altered["endpoints"][COORDINATOR]
        self.registry.write_text(json.dumps(altered))
        self.call("managed-sweep")
        declined = self.call("managed-show", self.attempt_id)["notices"]["primary"]
        self.assertEqual(declined["state"], "pending")
        self.assertEqual(self.call("inbox")["records"], [])
        self.registry.write_text(json.dumps(original))
        self.call("managed-sweep")
        stored = self.call("managed-show", self.attempt_id)["notices"]["primary"]
        self.assertEqual(stored["id"], declined["id"])
        self.assertEqual(stored["state"], "stored")


if __name__ == "__main__":
    unittest.main()
