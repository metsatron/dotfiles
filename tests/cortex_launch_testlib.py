"""Shared helpers for the cortex-launch tests. All scratch files live under /tmp/cortex-launch."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP_ROOT = Path("/tmp/cortex-launch")
TMP_ROOT.mkdir(parents=True, exist_ok=True)
CLI = ROOT / "all/.local/bin/cortex-launch"
ORG = ROOT / "cortex-launch.org"


def clean_env(**overrides):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("CORTEX_LAUNCH_") and k not in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")}
    env["PATH"] = env.get("PATH", "")
    env.update({k: str(v) for k, v in overrides.items()})
    return env


def run(argv, env=None, input_text=None, cwd=None):
    return subprocess.run(
        [str(a) for a in argv],
        env=env if env is not None else clean_env(),
        input=input_text,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )


def tempdir(prefix="cl-"):
    return tempfile.TemporaryDirectory(prefix=prefix, dir=TMP_ROOT)


def tangle_blocks(org_path=ORG):
    text = Path(org_path).read_text()
    pattern = re.compile(
        r"^#\+BEGIN_SRC\s+\S+[^\n]*:tangle\s+(\S+)[^\n]*\n(.*?)^#\+END_SRC\s*$",
        re.M | re.S,
    )
    blocks = {}
    for match in pattern.finditer(text):
        path, body = match.group(1), match.group(2)
        if path != "no":
            blocks[path] = body
    return blocks


def write_executable(path: Path, text: str):
    path.write_text(text)
    path.chmod(0o755)
    return path


def run_script(script: Path, *args, env=None, input_text=None, cwd=None):
    return run([script, *args], env=env, input_text=input_text, cwd=cwd)


def which(env, name: str):
    return shutil.which(name, path=env.get("PATH", ""))


def fixture_registry(keys=("fixture-client", "fixture-hub", "fixture-companion"),
                     roles=("client", "hub", "companion")):
    machines = []
    for key, role in zip(keys, roles):
        machines.append({"key": key, "hostnames": [key], "ssh_alias": key, "role": role})
    return {"schema": "fixture.machine-registry.v1", "machines": machines}


def fixture_router(options=None):
    return {
        "schema": "dotcortex.fleet-router.v2",
        "transport": {
            "kind": "ssh-exec",
            "hub_machine_key": "fixture-hub",
            "hub_ssh_alias": "fixture-hub",
            "ssh_options": options or {
                "BatchMode": "yes",
                "PasswordAuthentication": "no",
                "KbdInteractiveAuthentication": "no",
                "PreferredAuthentications": "publickey",
                "ConnectTimeout": "10",
                "ConnectionAttempts": "1",
            },
        },
    }


def fixture_action(action_id, argv, *, label=None, group="test", workdir="~",
                   roles=("client", "hub"), effect="look", confirm=False, limit=30):
    return {
        "id": action_id,
        "label": label or f"Test: {action_id}",
        "group": group,
        "argv": [str(a) for a in argv],
        "workdir": str(workdir),
        "roles": list(roles),
        "effect": effect,
        "confirm": confirm,
        "time_limit_seconds": limit,
    }


def fixture_catalogue(actions):
    return {
        "schema": "dotcortex.cortex-launch.catalogue.v1",
        "revision": 1,
        "actions": list(actions),
    }


FAKE_TERMINAL = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
log = os.environ["CORTEX_LAUNCH_TEST_TERMINAL_LOG"]
record = {"program": os.path.basename(sys.argv[0]), "argv": sys.argv[1:], "cwd": os.getcwd(),
          "display": os.environ.get("DISPLAY"),
          "wayland": os.environ.get("WAYLAND_DISPLAY")}
with open(log, "a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\n")
args = sys.argv[1:]
workdir = None
index = 0
rest = []
while index < len(args):
    if args[index] == "--directory" and index + 1 < len(args):
        workdir = args[index + 1]
        index += 2
    elif args[index] in ("--working-directory", "--workdir") and index + 1 < len(args):
        workdir = args[index + 1]
        index += 2
    elif args[index] in ("--hold",):
        index += 1
    elif args[index] in ("-x", "-e"):
        rest = args[index + 1:]
        break
    elif args[index] == "start":
        index += 1
        while index < len(args):
            if args[index] == "--cwd" and index + 1 < len(args):
                workdir = args[index + 1]
                index += 2
            elif args[index] == "--":
                rest = args[index + 1:]
                break
            else:
                index += 1
        break
    else:
        rest = args[index:]
        break
if rest and os.environ.get("CORTEX_LAUNCH_TEST_NO_EXEC") != "1":
    sys.exit(subprocess.run(rest, cwd=workdir or os.getcwd(), env=os.environ).returncode)
sys.exit(0)
'''


def install_fake_terminal(bin_dir: Path, name="kitty"):
    _ = bin_dir / name
    path = write_executable(bin_dir / name, FAKE_TERMINAL)
    return path


FAKE_TMUX = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
log = os.environ["CORTEX_LAUNCH_TEST_TMUX_LOG"]
args = sys.argv[1:]
record = {"program": os.path.basename(sys.argv[0]), "argv": args, "cwd": os.getcwd()}
with open(log, "a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\n")
workdir = None
rest = []
index = 1 if args and args[0] == "new-session" else 0
while index < len(args):
    if args[index] in ("-s", "-n", "-t") and index + 1 < len(args):
        index += 2
    elif args[index] in ("-d", "-D", "-E", "-P", "-X"):
        index += 1
    elif args[index] == "-c" and index + 1 < len(args):
        workdir = args[index + 1]
        index += 2
    else:
        rest = args[index:]
        break
if rest and os.environ.get("CORTEX_LAUNCH_TEST_NO_EXEC") != "1":
    subprocess.run(rest, cwd=workdir or os.getcwd(), env=os.environ)
sys.exit(0)
'''


FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
log = os.environ["CORTEX_LAUNCH_TEST_SSH_LOG"]
record = {"program": os.path.basename(sys.argv[0]), "argv": sys.argv[1:], "cwd": os.getcwd()}
with open(log, "a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\n")
sys.exit(int(os.environ.get("CORTEX_LAUNCH_TEST_SSH_RC", "0")))
'''


def install_fake_ssh(bin_dir: Path, name="ssh"):
    return write_executable(bin_dir / name, FAKE_SSH)


def install_fake_tmux(bin_dir: Path, name="tmux"):
    return write_executable(bin_dir / name, FAKE_TMUX)


def log_records(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def terminal_log(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def receipts(directory: Path):
    if not directory.exists():
        return []
    return [json.loads(p.read_text()) for p in sorted(directory.glob("*.json"))]


def wait_for_receipts(directory: Path, count=1, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = receipts(directory)
        if len(found) >= count:
            return found
        time.sleep(0.02)
    return receipts(directory)


def write_json(path: Path, value):
    path.write_text(json.dumps(value, indent=2, default=str) + "\n")
    return path
