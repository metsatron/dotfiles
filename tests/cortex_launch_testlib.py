"""Shared helpers for the cortex-launch tests. All scratch files live under /tmp/cortex-launch."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP_ROOT = Path("/tmp/cortex-launch")
TMP_ROOT.mkdir(parents=True, exist_ok=True)
CLI = ROOT / "all/.local/bin/cortex-launch"
ORG = ROOT / "cortex-launch.org"


def clean_env(**overrides):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CORTEX_LAUNCH_")}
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
