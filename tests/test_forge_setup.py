#!/usr/bin/env python3
"""Tests for the Forgejo/Woodpecker service setup module (services-forge.org)."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.machinery
import io
import importlib.util
import json
import lzma
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
TMP_BASE = Path(os.environ.get("FORGE_TEST_TMP", "/tmp/forgejo-setup"))


def tmpdir(prefix: str = "test-"):
    TMP_BASE.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=str(TMP_BASE))


def run(cmd, env=None, input_text=None, timeout=30):
    full_env = os.environ.copy()
    if env:
        full_env.update({k: str(v) for k, v in env.items()})
    return subprocess.run(cmd, text=True, capture_output=True, env=full_env, input=input_text, timeout=timeout)


def script(name: str) -> Path:
    path = ROOT / "all/.local/bin" / name
    if not path.exists():
        raise AssertionError(f"missing generated script {path}; tangle services-forge.org")
    return path


def job_shell_with_config(base: Path, **overrides) -> Path:
    """Copy forge-job-shell beside a read-only-style config for direct tests."""
    base.mkdir(parents=True, exist_ok=True)
    target = base / "forge-job-shell"
    shutil.copy2(script("forge-job-shell"), target)
    workspace = overrides.get("workspace", str(base / "workspace"))
    Path(workspace).mkdir(parents=True, exist_ok=True)
    values = {
        "bwrap": "/usr/bin/bwrap",
        "slirp": "/usr/bin/slirp4netns",
        "real_sh": "/bin/sh",
        "real_bash": "/bin/bash",
        "sysroot": "",
        "workspace": workspace,
        "root_bytes": "67108864",
        "build_lock": "",
    }
    values.update(overrides)
    config = base / "forge-job-shell.conf"
    config.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    return target


def write_service_identity(pid_file: Path, pid: int, role: str, kind: str = "service") -> None:
    bin_dir = str(ROOT / "all/.local/bin")
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import forge_common
    if not forge_common.write_process_record(pid_file, pid, role, kind, expected_uid=os.geteuid()):
        raise AssertionError(f"could not write process identity for {pid_file}")


def tree_snapshot(root: Path) -> dict:
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(root).as_posix()
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", os.readlink(path))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", stat.S_IMODE(st.st_mode))
            elif stat.S_ISREG(st.st_mode):
                out[rel] = ("file", stat.S_IMODE(st.st_mode), hashlib.sha256(path.read_bytes()).hexdigest())
            else:
                out[rel] = ("other", st.st_mode)
    return out


def tree_diff(before: dict, after: dict) -> list:
    changes = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            changes.append((key, before.get(key), after.get(key)))
    return changes


def org_tangle_paths():
    rows = []
    for org_file in sorted(ROOT.glob("services-forge*.org")):
        text = org_file.read_text(encoding="utf-8")
        for match in re.finditer(r"^#\+BEGIN_SRC\s+(\S+)\s+([^\n]*)$", text, re.M):
            line = match.group(0)
            # The tangle target appears on the BEGIN line.
            target = re.search(r":tangle\s+(\S+)", line)
            if not target:
                continue
            shebang = re.search(r':shebang\s+"([^"]+)"', line)
            executable = ":tangle-mode (identity #o755)" in line
            rows.append((target.group(1), shebang.group(1) if shebang else None, executable))
    return rows


def key_has_effect_in_source(text: str, key: str) -> bool:
    import ast
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    loaded_names = {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str) or node.value != key:
            continue
        immediate = parents.get(node)
        if isinstance(immediate, ast.Expr):
            continue
        current = node
        dead = False
        while current in parents:
            parent = parents[current]
            if isinstance(parent, ast.Assign):
                targets = [target.id for target in parent.targets if isinstance(target, ast.Name)]
                if targets and all(target not in loaded_names for target in targets):
                    dead = True
                break
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module, ast.ClassDef)):
                break
            current = parent
        if not dead:
            return True
    return False


def make_fake_supervisor(base: Path) -> Path:
    path = base / "fake-supervise"
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import os, socket, sys, time\n"
        "from pathlib import Path\n"
        "role = sys.argv[sys.argv.index('--role') + 1]\n"
        "env_file = Path(os.environ['FORGE_ENV_FILE'])\n"
        "root = env_file.resolve().parents[2]\n"
        "ports = []\n"
        "if role == 'forgejo':\n"
        "    for line in (root / 'etc/forgejo/app.ini').read_text().splitlines():\n"
        "        if line.strip().startswith('HTTP_PORT'):\n"
        "            ports.append(int(line.split('=', 1)[1].strip()))\n"
        "elif role == 'woodpecker':\n"
        "    for line in (root / 'etc/woodpecker/server.env').read_text().splitlines():\n"
        "        if line.startswith('WOODPECKER_SERVER_ADDR=') or line.startswith('WOODPECKER_GRPC_ADDR='):\n"
        "            ports.append(int(line.strip().rsplit(':', 1)[1]))\n"
        "fail_port = os.environ.get('FAKE_FAIL_PORT', '')\n"
        "if fail_port and int(fail_port) in ports:\n"
        "    sys.exit(9)\n"
        "state_dir = Path(os.environ['FORGE_STATE_DIR'])\n"
        "state_dir.mkdir(parents=True, exist_ok=True)\n"
        "sys.path.insert(0, str(root / 'usr/local/lib/forge-setup/bin'))\n"
        "from forge_common import write_process_record\n"
        "assert write_process_record(state_dir / (role + '.pid'), os.getpid(), role, 'service', expected_uid=os.geteuid())\n"
        "assert write_process_record(state_dir / (role + '.supervisor.pid'), os.getpid(), role, 'supervisor', expected_uid=os.geteuid())\n"
        "persist = Path(os.environ.get('FORGE_PERSISTENT_STATE_DIR', '/var/lib/forge-setup'))\n"
        "persist.mkdir(parents=True, exist_ok=True)\n"
        "(persist / ('supervise-' + role + '.json')).write_text('{\"started_before\": true}\\n')\n"
        "sockets = []\n"
        "for port in ports:\n"
        "    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "    sock.bind(('127.0.0.1', port))\n"
        "    sock.listen(5)\n"
        "    sockets.append(sock)\n"
        "time.sleep(120)\n"
    )
    path.chmod(0o755)
    return path


def fixture_ctl_env(root: Path, fake_supervisor: Path, extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env.update({
        "FORGE_SETUP_ROOT": str(root),
        "FORGE_ENV_FILE": str(root / "etc/forge/forge.env"),
        "FORGE_STATE_DIR": str(root / "run/forge"),
        "FORGE_START_GATE_DIR": str(root / "var/lib/forge-setup"),
        "FORGE_PERSISTENT_STATE_DIR": str(root / "var/lib/forge-setup"),
        "FORGE_LOG_DIR": str(root / "var/log/forge"),
        "FORGE_SUPERVISE_BIN": str(fake_supervisor),
    })
    if extra:
        env.update(extra)
    return env


def tcp_port_answers(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.3)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


class ParityTests(unittest.TestCase):
    def test_org_and_generated_files_agree(self):
        rows = org_tangle_paths()
        self.assertGreater(len(rows), 0)
        declared = set()
        for rel, shebang, executable in rows:
            self.assertFalse(rel.startswith("/"), rel)
            path = ROOT / rel
            self.assertTrue(path.exists(), f"declared tangle output missing: {rel}")
            declared.add(rel)
            if shebang:
                first = path.read_text(encoding="utf-8").splitlines()[0]
                self.assertEqual(first, shebang, f"shebang mismatch in {rel}")
            if executable:
                self.assertTrue(os.access(path, os.X_OK), f"{rel} not executable")
        # No generated forge files may exist that the org source does not declare.
        generated = set()
        for base in ("all/.local/bin", "all/.local/share/dotcortex/forge"):
            target = ROOT / base
            if target.exists():
                for path in target.rglob("*"):
                    if path.is_file() and path.relative_to(ROOT).as_posix() not in ("all/.local/bin/dotfiles-batch.el",):
                        rel = path.relative_to(ROOT).as_posix()
                        if base.endswith("/forge") or Path(rel).name.startswith("forge-"):
                            generated.add(rel)
        undeclared = generated - declared
        self.assertFalse(undeclared, f"generated forge files not declared in org: {sorted(undeclared)}")


class ManifestAndPinTests(unittest.TestCase):
    def manifest_rows(self, text: str):
        rows = []
        for line in text.splitlines():
            if line.strip() and not line.startswith("#"):
                rows.append(line.split("|"))
        return rows

    def write_tar_gz(self, path: Path, entries: list[tuple[str, bytes | None, str]]) -> None:
        with tarfile.open(path, "w:gz") as archive:
            for name, payload, kind in entries:
                info = tarfile.TarInfo(name)
                if kind == "file":
                    data = payload or b""
                    info.size = len(data)
                    info.mode = 0o755
                    archive.addfile(info, io.BytesIO(data))
                elif kind == "symlink":
                    info.type = tarfile.SYMTYPE
                    info.linkname = (payload or b"").decode("utf-8")
                    archive.addfile(info)
                elif kind == "hardlink":
                    info.type = tarfile.LNKTYPE
                    info.linkname = (payload or b"").decode("utf-8")
                    archive.addfile(info)
                elif kind == "dir":
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    archive.addfile(info)
                else:
                    raise AssertionError(kind)

    def test_one_manifest_pins_three_binaries(self):
        manifest = ROOT / "all/.local/share/dotcortex/forge/manifest.ssv"
        rows = self.manifest_rows(manifest.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 3)
        by_name = {row[0]: row for row in rows}
        self.assertEqual(set(by_name), {"forgejo", "woodpecker-server", "woodpecker-agent"})
        self.assertEqual(by_name["forgejo"][1], "server")
        self.assertEqual(by_name["woodpecker-server"][1], "server")
        self.assertEqual(by_name["woodpecker-agent"][1], "agent")
        forgejo = by_name["forgejo"]
        self.assertEqual(forgejo[2], "15.0.15")
        self.assertIn("v15.0.15/forgejo-15.0.15-linux-amd64.xz", forgejo[3])
        self.assertEqual(forgejo[4], "413dd9f21c0c528c7904f892c8b996def58f17ae538396a3717fbbc2899d6c80")
        self.assertTrue(forgejo[5].endswith("forgejo-15.0.15-linux-amd64.xz.asc"))
        self.assertEqual(forgejo[6], "EB114F5E6C0DC2BCDD183550A4B61A2DC5923710")
        self.assertEqual(forgejo[8], "forgejo-15.0.15-linux-amd64")
        for name, member, digest in (
            ("woodpecker-server", "woodpecker-server", "ccb5575e4933b50c5a536ab87d781f5288f027c59bc7940cc7663c5fec27a530"),
            ("woodpecker-agent", "woodpecker-agent", "eae3f45dde45926919017c45e873a82009d32f056df3ad4bbaf3c12946be39f7"),
        ):
            row = by_name[name]
            self.assertEqual(row[2], "3.21.0")
            self.assertTrue(row[3].endswith(f"v3.21.0/{name}_linux_amd64.tar.gz"))
            self.assertEqual(row[4], digest)
            self.assertEqual(row[5], "NONE_PUBLISHED")
            self.assertEqual(row[6], "NONE_PUBLISHED")
            self.assertEqual(row[7], f"/usr/local/lib/forge-setup/bin/{name}")
            self.assertEqual(row[8], member)
        for row in rows:
            self.assertTrue(row[3].startswith("https://"))
            self.assertTrue(row[5] == "NONE_PUBLISHED" or row[5].startswith("https://"))
            self.assertNotIn("TO_BE_VERIFIED", row)
            self.assertTrue(row[7].startswith("/usr/local/lib/forge-setup/bin/"))

    def test_show_fetch_names_artifact_and_signature(self):
        result = run([str(script("forge-install-pins")), "--manifest", str(ROOT / "all/.local/share/dotcortex/forge/manifest.ssv"), "--show-fetch"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("forgejo-15.0.15-linux-amd64.xz", result.stdout)
        self.assertIn("forgejo-15.0.15-linux-amd64.xz.asc", result.stdout)
        self.assertIn("woodpecker-server_linux_amd64.tar.gz", result.stdout)
        self.assertIn("woodpecker-agent_linux_amd64.tar.gz", result.stdout)
        self.assertIn("NONE_PUBLISHED", result.stdout)
        self.assertEqual(result.stdout.count("checksum only, not signed"), 2)

    def test_install_refuses_while_checksum_placeholder_remains(self):
        with tmpdir() as td:
            base = Path(td)
            manifest = base / "manifest.ssv"
            text = (ROOT / "all/.local/share/dotcortex/forge/manifest.ssv").read_text(encoding="utf-8")
            text = text.replace("413dd9f21c0c528c7904f892c8b996def58f17ae538396a3717fbbc2899d6c80", "TO_BE_VERIFIED")
            manifest.write_text(text, encoding="utf-8")
            dest = base / "root"
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(base / "cache"), "--dest-root", str(dest), "--role", "server"])
            self.assertEqual(result.returncode, 3)
            self.assertIn("TO_BE_VERIFIED", result.stderr)
            self.assertFalse(dest.exists())

    def make_pin_fixture(self, base: Path):
        cache = base / "cache"
        cache.mkdir()
        primary = "EB114F5E6C0DC2BCDD183550A4B61A2DC5923710"
        subkey = "c" * 40
        forgejo_payload = b"#!/bin/sh\necho forgejo\n"
        forgejo_archive = cache / "forgejo-15.0.15-linux-amd64.xz"
        forgejo_archive.write_bytes(lzma.compress(forgejo_payload))
        (cache / "forgejo-15.0.15-linux-amd64.xz.asc").write_text("sig")
        server_payload = b"#!/bin/sh\necho woodpecker-server\n"
        server_archive = cache / "woodpecker-server_linux_amd64.tar.gz"
        self.write_tar_gz(server_archive, [("woodpecker-server", server_payload, "file")])
        agent_payload = b"#!/bin/sh\necho woodpecker-agent\n"
        agent_archive = cache / "woodpecker-agent_linux_amd64.tar.gz"
        self.write_tar_gz(agent_archive, [("woodpecker-agent", agent_payload, "file")])
        keyring = base / "keys.gpg"
        keyring.write_bytes(b"keyring")
        gpg = base / "gpg"
        gpg.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" >> '" + str(base / "gpg-calls") + "'\n"
            "printf '[GNUPG:] VALIDSIG %s 2026-12-23 1798000000 0 4 0 1 8 00 %s\\n' '" + subkey + "' '" + primary + "'\n"
        )
        gpg.chmod(0o755)
        digests = {
            "forgejo": hashlib.sha256(forgejo_archive.read_bytes()).hexdigest(),
            "woodpecker-server": hashlib.sha256(server_archive.read_bytes()).hexdigest(),
            "woodpecker-agent": hashlib.sha256(agent_archive.read_bytes()).hexdigest(),
        }
        return cache, keyring, gpg, digests, primary, subkey, forgejo_payload, server_payload, agent_payload

    def write_pin_manifest(self, base: Path, cache: Path, digests: dict[str, str], name: str = "manifest.ssv", edit=None) -> Path:
        rows = self.manifest_rows((ROOT / "all/.local/share/dotcortex/forge/manifest.ssv").read_text(encoding="utf-8"))
        out_lines = ["# name|role|version|artifact_url|sha256|signature_url|signer_key|install_path|archive_member"]
        for row in rows:
            row = list(row)
            row[4] = digests[row[0]]
            if edit is not None:
                edit(row)
            out_lines.append("|".join(row))
        manifest = base / name
        manifest.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
        return manifest

    def test_verified_install_and_refusals(self):
        with tmpdir() as td:
            base = Path(td)
            cache, keyring, gpg, digests, _primary, _subkey, forgejo_payload, server_payload, agent_payload = self.make_pin_fixture(base)
            manifest = self.write_pin_manifest(base, cache, digests)
            dest = base / "root"
            env = {"FORGE_GPG_BIN": str(gpg)}
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(dest), "--role", "server"], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("checksum only, not signed", result.stdout)
            self.assertIn("checksum only, not signed", result.stderr + result.stdout)
            installed_forgejo = dest / "usr/local/lib/forge-setup/bin/forgejo"
            installed_server = dest / "usr/local/lib/forge-setup/bin/woodpecker-server"
            self.assertEqual(installed_forgejo.read_bytes(), forgejo_payload)
            self.assertEqual(installed_server.read_bytes(), server_payload)
            self.assertTrue(os.access(installed_forgejo, os.X_OK))
            self.assertFalse((dest / "usr/local/lib/forge-setup/bin/woodpecker-agent").exists())

            # The unsigned agent row installs without running gpg or needing a keyring.
            gpg_calls = base / "gpg-calls"
            gpg_calls.unlink(missing_ok=True)
            agent_dest = base / "agentroot"
            agent_env = {"FORGE_GPG_BIN": str(base / "missing-gpg")}
            agent_result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(cache), "--keyring", str(base / "missing-keyring"), "--dest-root", str(agent_dest), "--role", "agent"], env=agent_env)
            self.assertEqual(agent_result.returncode, 0, agent_result.stderr)
            self.assertIn("checksum only, not signed", agent_result.stdout)
            self.assertEqual((agent_dest / "usr/local/lib/forge-setup/bin/woodpecker-agent").read_bytes(), agent_payload)
            self.assertFalse(gpg_calls.exists())

            # Wrong digest fails before installing.
            bad_manifest = base / "bad.ssv"
            bad_text = manifest.read_text(encoding="utf-8").replace(digests["woodpecker-server"], "0" * 64)
            bad_manifest.write_text(bad_text)
            bad_dest = base / "badroot"
            result = run([str(script("forge-install-pins")), "--manifest", str(bad_manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(bad_dest), "--role", "server"], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("sha256 mismatch", result.stderr)
            self.assertFalse(bad_dest.exists())

            # A signature under a subkey of the pinned primary key is accepted above;
            # one whose primary key is not the pinned one is refused.
            bad_gpg = base / "bad-gpg"
            bad_gpg.write_text("#!/bin/sh\nprintf '[GNUPG:] VALIDSIG %s 2026-12-23 1798000000 0 4 0 1 8 00 %s\\n' '" + ("d" * 40) + "' '" + ("b" * 40) + "'\n")
            bad_gpg.chmod(0o755)
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(base / "sigroot"), "--role", "server"], env={"FORGE_GPG_BIN": str(bad_gpg)})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("signature verification failed", result.stderr)
            self.assertFalse((base / "sigroot").exists())

            # A missing signature is never read as a good one: empty and unknown values are refused.
            for name, sig_value, key_value in (
                ("empty-sig.ssv", "", "NONE_PUBLISHED"),
                ("unknown-sig.ssv", "NONE", "NONE"),
                ("unknown-key.ssv", "NONE_PUBLISHED", "not-a-fingerprint"),
                ("half-none.ssv", "NONE_PUBLISHED", "a" * 40),
            ):
                def edit(row, sig_value=sig_value, key_value=key_value):
                    if row[0] == "woodpecker-agent":
                        row[5] = sig_value
                        row[6] = key_value
                policy_manifest = self.write_pin_manifest(base, cache, digests, name=name, edit=edit)
                refused = run([str(script("forge-install-pins")), "--manifest", str(policy_manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(base / ("refused-" + name)), "--role", "agent"], env=env)
                self.assertNotEqual(refused.returncode, 0, name + refused.stdout + refused.stderr)
                self.assertFalse((base / ("refused-" + name)).exists())

            # No downloader is hidden in the installer.
            text = script("forge-install-pins").read_text(encoding="utf-8")
            self.assertNotIn("urllib.request", text)
            self.assertNotIn("curl ", text)
            self.assertNotIn("wget ", text)

    def test_woodpecker_tar_gz_requires_exactly_one_plain_regular_member(self):
        with tmpdir() as td:
            base = Path(td)
            cache, keyring, gpg, _digests, _primary, _subkey, _f, _s, _a = self.make_pin_fixture(base)
            payload = b"#!/bin/sh\necho agent\n"
            bad_archives = {
                "symlink": [("woodpecker-agent", b"target", "symlink")],
                "hardlink": [("woodpecker-agent", b"target", "hardlink")],
                "path": [("bin/woodpecker-agent", payload, "file")],
                "path-plus-plain": [("bin/woodpecker-agent", payload, "file"), ("woodpecker-agent", payload, "file")],
                "duplicate": [("woodpecker-agent", payload, "file"), ("woodpecker-agent", payload, "file")],
                "missing": [("other-name", payload, "file")],
                "directory": [("woodpecker-agent", None, "dir")],
            }
            env = {"FORGE_GPG_BIN": str(gpg)}
            for label, entries in bad_archives.items():
                case = base / label
                case_cache = case / "cache"
                case_cache.mkdir(parents=True)
                archive = case_cache / "woodpecker-agent_linux_amd64.tar.gz"
                self.write_tar_gz(archive, entries)
                digests = {"woodpecker-agent": hashlib.sha256(archive.read_bytes()).hexdigest()}
                manifest = self.write_pin_manifest(case, cache, {"forgejo": "0" * 64, "woodpecker-server": "0" * 64, "woodpecker-agent": digests["woodpecker-agent"]}, name="manifest.ssv")
                # Only the agent row is used.
                lines = [line for line in manifest.read_text(encoding="utf-8").splitlines() if line.startswith("#") or line.startswith("woodpecker-agent|")]
                manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
                dest = case / "root"
                result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(case_cache), "--keyring", str(keyring), "--dest-root", str(dest), "--role", "agent"], env=env)
                self.assertNotEqual(result.returncode, 0, label + result.stdout + result.stderr)
                self.assertFalse(dest.exists(), label)
                self.assertNotIn("Traceback", result.stderr, label)

            # The good single regular member installs, and its checksum is compared before unpacking.
            good_cache = base / "good-cache"
            good_cache.mkdir()
            good_archive = good_cache / "woodpecker-agent_linux_amd64.tar.gz"
            self.write_tar_gz(good_archive, [("woodpecker-agent", payload, "file")])
            good_digest = hashlib.sha256(good_archive.read_bytes()).hexdigest()
            manifest = base / "good-manifest.ssv"
            rows = self.manifest_rows((ROOT / "all/.local/share/dotcortex/forge/manifest.ssv").read_text(encoding="utf-8"))
            out = ["# header"]
            for row in rows:
                if row[0] != "woodpecker-agent":
                    continue
                row = list(row)
                row[4] = good_digest
                out.append("|".join(row))
            manifest.write_text("\n".join(out) + "\n", encoding="utf-8")
            dest = base / "good-root"
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(good_cache), "--keyring", str(keyring), "--dest-root", str(dest), "--role", "agent"], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((dest / "usr/local/lib/forge-setup/bin/woodpecker-agent").read_bytes(), payload)
            # A checksum mismatch refuses before any unpacking and leaves no destination.
            manifest.write_text(manifest.read_text(encoding="utf-8").replace(good_digest, "f" * 64), encoding="utf-8")
            bad_dest = base / "bad-tar-root"
            mismatch = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(good_cache), "--keyring", str(keyring), "--dest-root", str(bad_dest), "--role", "agent"], env=env)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn("sha256 mismatch", mismatch.stderr)
            self.assertFalse(bad_dest.exists())


class RootSetupTests(unittest.TestCase):
    def make_root(self, base: Path, home_mode: int = 0o750, mounted: bool = True):
        root = base / "root"
        (root / "etc").mkdir(parents=True)
        (root / "etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\noperator:x:1000:1000::/home/operator:/bin/bash\n", encoding="utf-8")
        (root / "etc/group").write_text("root:x:0:\noperator:x:1000:\n", encoding="utf-8")
        home = root / "home/operator"
        home.mkdir(parents=True)
        os.chmod(home, home_mode)
        for existing in ("var/lib", "var/log", "usr/local/lib"):
            (root / existing).mkdir(parents=True, exist_ok=True)
        (root / "proc/self").mkdir(parents=True)
        if mounted:
            (root / "proc/self/mountinfo").write_text("1 0 8:1 / /srv/scratch rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
            scratch = root / "srv/scratch"
            scratch.mkdir(parents=True)
            (scratch / ".forge-volume").write_text("forge-scratch-v1\n", encoding="utf-8")
        else:
            (root / "proc/self/mountinfo").write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n", encoding="utf-8")
        return root, home

    def base_args(self, root: Path, home: Path, host: str):
        return [
            str(script("forge-root-setup")), "--root", str(root), "--host", host,
            "--operator", "operator",
            "--forge-origin", "https://forge.test", "--woodpecker-origin", "https://ci.test",
            "--grpc-host", "forge.test", "--forge-admin", "admin-test",
        ]

    def test_service_users_can_reach_programs_and_data_whatever_the_umask(self):
        for host in ("kikin-kushi", "t480s"):
            with self.subTest(host=host), tmpdir() as td:
                root, home = self.make_root(Path(td))
                command = shlex.join(self.base_args(root, home, host) + ["--apply"])
                result = run(["/bin/sh", "-c", "umask 077; exec " + command])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                folders = ["usr/local/lib/forge-setup", "usr/local/lib/forge-setup/bin"]
                if host == "kikin-kushi":
                    folders.append("srv/scratch/forge")
                for folder in folders:
                    self.assertTrue((root / folder).stat().st_mode & 0o001, folder)
                # A folder left too strict by an earlier run is repaired by the next one.
                os.chmod(root / folders[1], 0o700)
                again = run(["/bin/sh", "-c", "umask 077; exec " + command])
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertEqual((root / folders[1]).stat().st_mode & 0o777, 0o755)

    def test_first_agent_dry_run_works_before_the_allowlist_is_installed(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            code = (
                "import importlib.machinery, importlib.util, sys\n"
                "from pathlib import Path\n"
                "loader = importlib.machinery.SourceFileLoader('rs', sys.argv[1])\n"
                "spec = importlib.util.spec_from_loader('rs', loader)\n"
                "mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)\n"
                "s = mod.Setup(Path(sys.argv[2]), 'agent', 't480s', False, 'operator', False)\n"
                "s._egress_rules = 'rules from preflight'; s._egress_need_uid = True\n"
                "s.ensure_agent_net()\n"
            )
            result = run([sys.executable, "-c", code, str(script("forge-root-setup")), str(root)])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("/etc/forge/agent-egress.nft", result.stdout)
            self.assertFalse((root / "etc/forge").exists())

    def test_dry_run_prints_steps_and_changes_nothing(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            result = run(self.base_args(root, home, "kikin-kushi"))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DRY-RUN: ensure user: forgejo", result.stdout)
            self.assertIn("DRY-RUN: ensure user: woodpecker", result.stdout)
            self.assertIn("DRY-RUN: create directory: /srv/scratch/forge/forgejo", result.stdout)
            self.assertIn("DRY-RUN: install file: /etc/cron.d/helmcortex-forge", result.stdout)
            self.assertIn("KEEP: operator home", result.stdout)
            self.assertNotIn("forgejo:", (root / "etc/passwd").read_text(encoding="utf-8"))
            self.assertFalse((root / "srv/scratch/forge").exists())
            self.assertFalse((root / "etc/cron.d/helmcortex-forge").exists())
            self.assertEqual(home.stat().st_mode & 0o777, 0o750)

    def test_refuses_existing_user_directory_and_file_of_the_same_name_before_changes(self):
        with tmpdir() as td:
            base = Path(td)
            # Pre-existing user with the service name.
            root, home = self.make_root(base / "u")
            passwd = root / "etc/passwd"
            passwd.write_text(passwd.read_text(encoding="utf-8") + "forgejo:x:390:390::/var/lib/forgejo:/bin/bash\n", encoding="utf-8")
            group = root / "etc/group"
            group.write_text(group.read_text(encoding="utf-8") + "forgejo:x:390:\n", encoding="utf-8")
            args = self.base_args(root, home, "kikin-kushi")
            before = passwd.read_text(encoding="utf-8")
            res = run(args + ["--apply"])
            self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
            self.assertIn("REFUSED: user forgejo", res.stderr)
            self.assertEqual(passwd.read_text(encoding="utf-8"), before)
            self.assertFalse((root / "var/lib/forge-setup/state.json").exists())
            self.assertFalse((root / "etc/forgejo").exists())

            # Pre-existing managed directory keeps its mode.
            root2, home2 = self.make_root(base / "d")
            (root2 / "etc/forge").mkdir(mode=0o777)
            os.chmod(root2 / "etc/forge", 0o777)
            res2 = run(self.base_args(root2, home2, "kikin-kushi") + ["--apply"])
            self.assertEqual(res2.returncode, 3, res2.stdout + res2.stderr)
            self.assertIn("REFUSED: directory /etc/forge", res2.stderr)
            self.assertEqual((root2 / "etc/forge").stat().st_mode & 0o777, 0o777)
            self.assertNotIn("forgejo:", (root2 / "etc/passwd").read_text(encoding="utf-8"))
            self.assertFalse((root2 / "var/lib/forge-setup/state.json").exists())

            # Pre-existing managed file is never taken over.
            root3, home3 = self.make_root(base / "f")
            cron = root3 / "etc/cron.d/helmcortex-forge"
            cron.parent.mkdir(parents=True)
            cron.write_text("EXISTING=1\n", encoding="utf-8")
            res3 = run(self.base_args(root3, home3, "kikin-kushi") + ["--apply"])
            self.assertEqual(res3.returncode, 3, res3.stdout + res3.stderr)
            self.assertIn("REFUSED: file /etc/cron.d/helmcortex-forge", res3.stderr)
            self.assertEqual(cron.read_text(encoding="utf-8"), "EXISTING=1\n")
            self.assertNotIn("forgejo:", (root3 / "etc/passwd").read_text(encoding="utf-8"))

    def test_refuses_preexisting_group_before_any_change_and_never_deletes_it(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base / "server-group")
            group_file = root / "etc/group"
            group_file.write_text(group_file.read_text(encoding="utf-8") + "forgejo:x:1500:\n", encoding="utf-8")
            before = tree_snapshot(root)
            args = self.base_args(root, home, "kikin-kushi")
            res = run(args + ["--apply"])
            self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
            self.assertIn("REFUSED: group forgejo", res.stderr)
            self.assertEqual(tree_snapshot(root), before)

            root2, home2 = self.make_root(base / "agent-group")
            group_file2 = root2 / "etc/group"
            group_file2.write_text(group_file2.read_text(encoding="utf-8") + "woodpecker-agent:x:1501:\n", encoding="utf-8")
            before2 = tree_snapshot(root2)
            args2 = self.base_args(root2, home2, "t480s")
            res2 = run(args2 + ["--apply"])
            self.assertEqual(res2.returncode, 3, res2.stdout + res2.stderr)
            self.assertIn("REFUSED: group woodpecker-agent", res2.stderr)
            self.assertEqual(tree_snapshot(root2), before2)

    def test_first_apply_refuses_preexisting_empty_and_data_directories_before_any_change(self):
        with tmpdir() as td:
            base = Path(td)
            cases = (
                ("server-empty", "kikin-kushi", "srv/scratch/forge", None),
                ("server-data", "kikin-kushi", "srv/scratch/forge", "PRE_EXISTING_USER_DATA.txt"),
                ("agent-empty", "t480s", "var/lib/forge-agent/workspace", None),
                ("agent-data", "t480s", "var/lib/forge-agent/workspace", "PRE_EXISTING_WS.txt"),
            )
            for name, host, rel, filename in cases:
                root, home = self.make_root(base / name)
                existing = root / rel
                existing.mkdir(parents=True)
                if filename:
                    (existing / filename).write_text("was here before setup\n", encoding="utf-8")
                before = tree_snapshot(root)
                result = run(self.base_args(root, home, host) + ["--apply"])
                self.assertEqual(result.returncode, 3, f"{name}: {result.stdout}{result.stderr}")
                self.assertIn("REFUSED: directory", result.stderr)
                self.assertIn("kept-path record", result.stderr)
                self.assertNotIn("adopt kept directory", result.stdout)
                self.assertEqual(tree_snapshot(root), before, f"{name} changed pre-existing tree")
                if filename:
                    self.assertEqual((existing / filename).read_text(encoding="utf-8"), "was here before setup\n")
            # A pre-existing secret-bearing directory is refused as well, not adopted.
            root, home = self.make_root(base / "secret-dir")
            secret = root / "etc/forgejo/secrets/forgejo.env"
            secret.parent.mkdir(parents=True)
            secret.write_text("SECRET=pre-existing\n", encoding="utf-8")
            before = tree_snapshot(root)
            refused = run(self.base_args(root, home, "kikin-kushi") + ["--apply"])
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertEqual(tree_snapshot(root), before)
            self.assertEqual(secret.read_text(encoding="utf-8"), "SECRET=pre-existing\n")

    def test_pre_existing_data_survives_every_order_of_apply_stop_undo_and_purge(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            data_dir = root / "srv/scratch/forge"
            data_dir.mkdir(parents=True)
            marker = data_dir / "PRE_EXISTING_KEEP.txt"
            marker.write_text("keep before setup\n", encoding="utf-8")
            args = self.base_args(root, home, "kikin-kushi")
            before = tree_snapshot(root)
            # Stop before any mutation: simulate a crash at the first ensure_user call.
            old_env = os.environ.get("FORGE_MOUNTINFO_FILE")
            os.environ["FORGE_MOUNTINFO_FILE"] = str(root / "proc/self/mountinfo")
            mod = self.load_root_setup_module()
            orig_ensure_user = mod.Setup.ensure_user
            def stop_now(self, *a, **kw):
                raise RuntimeError("stop")
            mod.Setup.ensure_user = stop_now
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        mod.Setup(root, "server", "kikin-kushi", True, "operator", True,
                                  "https://forge.test", "https://ci.test", "forge.test",
                                  None, "admin-test", "203.0.113.5").apply_all()
            finally:
                mod.Setup.ensure_user = orig_ensure_user
                if old_env is None:
                    os.environ.pop("FORGE_MOUNTINFO_FILE", None)
                else:
                    os.environ["FORGE_MOUNTINFO_FILE"] = old_env
            self.assertEqual(tree_snapshot(root), before)
            for extra in (["--apply"], ["--undo", "--apply"], ["--undo", "--purge-data", "--apply"],
                          ["--apply"], ["--undo", "--purge-data", "--apply"]):
                result = run(args + extra)
                if "--undo" in extra and "--apply" in extra and "no state" in result.stdout:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                else:
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertTrue(marker.is_file(), f"pre-existing data disappeared after {extra}")
                self.assertEqual(marker.read_text(encoding="utf-8"), "keep before setup\n")
                self.assertEqual(tree_snapshot(root), before, f"tree changed after {extra}")

    def test_undo_records_kept_paths_with_inode_and_owner_and_only_matching_paths_are_taken_back(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi")
            self.assertEqual(run(args + ["--apply"]).returncode, 0)
            secret = root / "etc/forgejo/secrets/secret_key"
            secret.write_text("SECRET=keep\n", encoding="utf-8")
            os.chmod(secret, 0o600)
            (root / "srv/scratch/forge/forgejo/USER_DATA.txt").write_text("data\n", encoding="utf-8")
            undone = run(args + ["--undo", "--apply"])
            self.assertEqual(undone.returncode, 0, undone.stdout + undone.stderr)
            record_path = root / "var/lib/forge-setup-kept.json"
            self.assertTrue(record_path.is_file())
            record = json.loads(record_path.read_text(encoding="utf-8"))
            self.assertEqual(record["schema"], "forge.kept-paths.v1")
            for abs_path in ("/srv/scratch/forge", "/etc/forgejo/secrets", "/etc/forgejo/secrets/secret_key"):
                self.assertIn(abs_path, record["entries"])
                entry = record["entries"][abs_path]
                st = (root / abs_path.lstrip("/")).lstat()
                self.assertEqual(entry["path"], abs_path)
                self.assertEqual(entry["inode"], st.st_ino)
                self.assertEqual(entry["uid"], st.st_uid)
                self.assertEqual(entry["gid"], st.st_gid)
            # A different inode at the same path does not fit the record and stops apply before changes.
            data_dir = root / "srv/scratch/forge"
            saved = {name: (data_dir / name).read_bytes() for name in ("forgejo/USER_DATA.txt",)}
            shutil.rmtree(data_dir)
            data_dir.mkdir(mode=0o750)
            (data_dir / "forgejo").mkdir()
            (data_dir / "forgejo/USER_DATA.txt").write_bytes(saved["forgejo/USER_DATA.txt"])
            before = tree_snapshot(root)
            refused = run(args + ["--apply"])
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("kept-path record", refused.stderr)
            self.assertEqual(tree_snapshot(root), before)
            # A record whose owner differs from the directory also refuses.
            original = record_path.read_text(encoding="utf-8")
            record["entries"]["/srv/scratch/forge"]["inode"] = data_dir.lstat().st_ino
            record["entries"]["/srv/scratch/forge"]["uid"] = data_dir.lstat().st_uid + 1
            record_path.write_text(json.dumps(record), encoding="utf-8")
            refused2 = run(args + ["--apply"])
            self.assertEqual(refused2.returncode, 3, refused2.stdout + refused2.stderr)
            record_path.write_text(original, encoding="utf-8")

    def test_undo_removes_or_names_backup_receipt_and_reapply_works_after_backup(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi") + ["--backup-client-address", "203.0.113.5"]
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            receipt = root / "var/lib/forge-setup/backup-last.json"
            receipt.write_text(json.dumps({"schema": "forge.backup.receipt.v1", "status": "ok", "finished_at": "2026-12-26T03:00:00+00:00"}) + "\n", encoding="utf-8")
            dry = run(args + ["--undo"])
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertTrue(receipt.is_file(), "dry-run undo must not remove the receipt")
            self.assertIn("backup receipt", dry.stdout)
            undone = run(args + ["--undo", "--apply"])
            self.assertEqual(undone.returncode, 0, undone.stdout + undone.stderr)
            self.assertIn("remove backup receipt: /var/lib/forge-setup/backup-last.json", undone.stdout)
            self.assertFalse(receipt.exists())
            self.assertFalse((root / "var/lib/forge-setup").exists())
            reapplied = run(args + ["--apply"])
            self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
            self.assertIn("applied state", reapplied.stdout)
            self.assertFalse(receipt.exists())

    def load_root_setup_module(self):
        loader = importlib.machinery.SourceFileLoader("forge_root_setup_test_mod", str(script("forge-root-setup")))
        spec = importlib.util.spec_from_loader("forge_root_setup_test_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_crash_before_rename_or_state_write_leaves_no_debris_and_corrupt_state_stops_undo(self):
        with tmpdir() as td:
            base = Path(td)
            mod = self.load_root_setup_module()
            # G2: stop between temp-file creation and rename, leaving a tracked .forge-* temp file.
            root, home = self.make_root(base / "g2")
            baseline = tree_snapshot(root)
            env = os.environ.copy()
            env["FORGE_MOUNTINFO_FILE"] = str(root / "proc/self/mountinfo")
            child_code = (
                "import importlib.machinery, importlib.util, os, sys\n"
                "from pathlib import Path\n"
                "loader = importlib.machinery.SourceFileLoader('m', sys.argv[1])\n"
                "spec = importlib.util.spec_from_loader('m', loader)\n"
                "mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)\n"
                "real_replace = mod.os.replace\n"
                "def crashing_replace(src, dst):\n"
                "    if '.forge-' in str(src) or '.forge-mark-' in str(src):\n"
                "        os._exit(17)\n"
                "    return real_replace(src, dst)\n"
                "mod.os.replace = crashing_replace\n"
                "s = mod.Setup(Path(sys.argv[2]), 'server', 'kikin-kushi', True, 'operator', True, "
                "'https://forge.test', 'https://ci.test', 'forge.test', None, 'admin-test', '203.0.113.5')\n"
                "s.apply_all()\n"
            )
            child = subprocess.run([sys.executable, "-c", child_code, str(script("forge-root-setup")), str(root)], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(child.returncode, 17, child.stdout + child.stderr)
            def leftovers():
                return [p for p in root.rglob("*") if p.name.startswith((".forge-", ".forge-mark-")) and p.name != ".forge-volume"]
            self.assertTrue(leftovers(), "expected a crashed temp file before undo")
            undo = run(self.base_args(root, home, "kikin-kushi") + ["--undo", "--purge-data", "--apply"], env={"FORGE_MOUNTINFO_FILE": env["FORGE_MOUNTINFO_FILE"]})
            self.assertEqual(undo.returncode, 0, undo.stdout + undo.stderr)
            self.assertFalse(leftovers())
            self.assertEqual(tree_diff(baseline, tree_snapshot(root)), [])

            # G3: crash while replacing state.json leaves a valid state.tmp and no state.json.
            root2, home2 = self.make_root(base / "g3")
            baseline2 = tree_snapshot(root2)
            old_mountinfo = os.environ.get("FORGE_MOUNTINFO_FILE")
            os.environ["FORGE_MOUNTINFO_FILE"] = str(root2 / "proc/self/mountinfo")
            real_replace = mod.os.replace
            def crash_state(src, dst):
                if str(src).endswith("state.tmp"):
                    raise OSError("simulated crash during state save")
                return real_replace(src, dst)
            mod.os.replace = crash_state
            try:
                with self.assertRaises(OSError):
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        mod.Setup(root2, "server", "kikin-kushi", True, "operator", True, "https://forge.test", "https://ci.test", "forge.test", None, "admin-test", "203.0.113.5").apply_all()
            finally:
                mod.os.replace = real_replace
                if old_mountinfo is None:
                    os.environ.pop("FORGE_MOUNTINFO_FILE", None)
                else:
                    os.environ["FORGE_MOUNTINFO_FILE"] = old_mountinfo
            self.assertFalse((root2 / "var/lib/forge-setup/state.json").exists())
            self.assertTrue((root2 / "var/lib/forge-setup/state.tmp").exists())
            undo2 = run(self.base_args(root2, home2, "kikin-kushi") + ["--undo", "--purge-data", "--apply"], env={"FORGE_MOUNTINFO_FILE": str(root2 / "proc/self/mountinfo")})
            self.assertEqual(undo2.returncode, 0, undo2.stdout + undo2.stderr)
            self.assertEqual(tree_diff(baseline2, tree_snapshot(root2)), [])
            self.assertFalse((root2 / "var/lib/forge-setup").exists())

            # G4: an unreadable state file stops undo and is kept with everything it installed.
            root3, home3 = self.make_root(base / "g4")
            args3 = self.base_args(root3, home3, "kikin-kushi")
            self.assertEqual(run(args3 + ["--apply"]).returncode, 0)
            state_path = root3 / "var/lib/forge-setup/state.json"
            state_path.write_text("{truncated", encoding="utf-8")
            helper = root3 / "usr/local/lib/forge-setup/bin/forge-backup"
            undo3 = run(args3 + ["--undo", "--purge-data", "--apply"])
            self.assertNotEqual(undo3.returncode, 0)
            self.assertIn("unreadable", undo3.stderr)
            self.assertEqual(state_path.read_text(encoding="utf-8"), "{truncated")
            self.assertTrue(helper.is_file())
            self.assertIn("forgejo:", (root3 / "etc/passwd").read_text(encoding="utf-8"))

    def test_stop_at_any_step_then_undo_and_reapply_works_for_server_and_agent(self):
        mod = self.load_root_setup_module()
        wrap_methods = (
            "ensure_user", "ensure_dir", "ensure_volume_marker", "ensure_file",
            "ensure_backup_key", "ensure_agent_net", "ensure_start_gate",
            "ensure_cron", "ensure_cgroup",
            "print_backup_target_line",
        )
        originals = {name: getattr(mod.Setup, name) for name in wrap_methods}
        real_fsync = mod.os.fsync
        mod.os.fsync = lambda fd: None

        class StopApply(Exception):
            pass

        def make_setup(root, role):
            host = "kikin-kushi" if role == "server" else "t480s"
            return mod.Setup(root, role, host, True, "operator", True,
                             "https://forge.test", "https://ci.test", "forge.test",
                             None, "admin-test", "203.0.113.5")

        try:
          for role in ("server", "agent"):
            with tmpdir() as td:
                base = Path(td)
                template = base / "template-root"
                root_seed, _home_seed = self.make_root(base / "seed")
                shutil.copytree(root_seed, template)
                old_env = os.environ.get("FORGE_MOUNTINFO_FILE")
                events = []
                def recording(name, orig):
                    def wrapper(self, *args, **kwargs):
                        label = name + "(" + ",".join(str(a)[:30] for a in args[:2]) + ")"
                        events.append(("before", label))
                        result = orig(self, *args, **kwargs)
                        events.append(("after", label))
                        return result
                    return wrapper
                for name in wrap_methods:
                    setattr(mod.Setup, name, recording(name, originals[name]))
                try:
                    probe_root = base / "probe"
                    shutil.copytree(template, probe_root)
                    os.environ["FORGE_MOUNTINFO_FILE"] = str(probe_root / "proc/self/mountinfo")
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        make_setup(probe_root, role).apply_all()
                finally:
                    for name in wrap_methods:
                        setattr(mod.Setup, name, originals[name])
                self.assertGreater(len(events), 20)

                for target in range(len(events)):
                    iter_root = base / f"stop-{target}"
                    shutil.copytree(template, iter_root)
                    os.environ["FORGE_MOUNTINFO_FILE"] = str(iter_root / "proc/self/mountinfo")
                    counter = {"i": 0}
                    def killing(name, orig):
                        def wrapper(self, *args, **kwargs):
                            if counter["i"] == target:
                                counter["i"] += 1
                                raise StopApply()
                            counter["i"] += 1
                            result = orig(self, *args, **kwargs)
                            if counter["i"] == target:
                                counter["i"] += 1
                                raise StopApply()
                            counter["i"] += 1
                            return result
                        return wrapper
                    for name in wrap_methods:
                        setattr(mod.Setup, name, killing(name, originals[name]))
                    stopped = False
                    try:
                        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            try:
                                make_setup(iter_root, role).apply_all()
                            except StopApply:
                                stopped = True
                    finally:
                        for name in wrap_methods:
                            setattr(mod.Setup, name, originals[name])
                    self.assertTrue(stopped, f"{role} stop point {target} was not reached")
                    with contextlib.redirect_stdout(io.StringIO()) as undo_out, contextlib.redirect_stderr(io.StringIO()) as undo_err:
                        try:
                            undo_rc = make_setup(iter_root, role).undo()
                        except SystemExit as exc:
                            undo_rc = exc.code
                    self.assertEqual(undo_rc, 0, f"{role} stop {target} undo failed: {undo_out.getvalue()} {undo_err.getvalue()}")
                    with contextlib.redirect_stdout(io.StringIO()) as re_out, contextlib.redirect_stderr(io.StringIO()) as re_err:
                        try:
                            rc = make_setup(iter_root, role).apply_all()
                        except SystemExit as exc:
                            rc = exc.code
                    self.assertEqual(rc, 0, f"{role} stop {target} re-apply failed: {re_out.getvalue()} {re_err.getvalue()}")
                    shutil.rmtree(iter_root)
                if old_env is None:
                    os.environ.pop("FORGE_MOUNTINFO_FILE", None)
                else:
                    os.environ["FORGE_MOUNTINFO_FILE"] = old_env
        finally:
            mod.os.fsync = real_fsync

    def test_root_setup_holds_cron_start_until_operator_starts_and_walk_through_order(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi") + ["--backup-client-address", "203.0.113.5"]
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
            for role in ("forgejo", "woodpecker"):
                self.assertTrue((root / f"run/forge/{role}.stop").is_file())
                self.assertTrue((root / f"var/lib/forge-setup/hold-{role}").is_file())
            self.assertIn("hold cron start", applied.stdout)
            self.assertTrue((root / "etc/cron.d/helmcortex-forge").is_file())
            again = run(args + ["--apply"])
            self.assertEqual(again.returncode, 0, again.stderr + again.stdout)
            self.assertIn("nothing changed", again.stdout)
            for role in ("forgejo", "woodpecker"):
                self.assertTrue((root / f"run/forge/{role}.stop").is_file())
            # After the operator starts by hand, a later apply must not re-arm the gates.
            for role in ("forgejo", "woodpecker"):
                (root / f"run/forge/{role}.stop").unlink()
                (root / f"var/lib/forge-setup/hold-{role}").unlink()
            after_start = run(args + ["--apply"])
            self.assertEqual(after_start.returncode, 0, after_start.stderr + after_start.stdout)
            for role in ("forgejo", "woodpecker"):
                self.assertFalse((root / f"run/forge/{role}.stop").exists())
                self.assertFalse((root / f"var/lib/forge-setup/hold-{role}").exists())

            # Walk the page order on this made-up root: secrets exist, services started, status is red
            # until the first backup receipt exists, then green.
            backup_secret = run([str(script("forge-secrets-init")), "--role", "backup", "--secrets-dir", str(root / "etc/forge/backup")])
            self.assertEqual(backup_secret.returncode, 0, backup_secret.stderr)
            self.assertTrue((root / "etc/forge/backup/borg.pass").is_file())
            for role in ("forgejo", "woodpecker"):
                result = run([str(script("forge-secrets-init")), "--role", role, "--secrets-dir", str(root / f"etc/{'forgejo' if role == 'forgejo' else 'woodpecker'}/secrets")])
                self.assertEqual(result.returncode, 0, result.stderr)
            db_paths = (root / "srv/scratch/forge/forgejo/data/forgejo.db", root / "srv/scratch/forge/woodpecker/woodpecker.db")
            for db in db_paths:
                conn = sqlite3.connect(db)
                conn.execute("CREATE TABLE t (id INTEGER)")
                conn.commit()
                conn.close()
            state_dir = root / "run/forge"
            write_service_identity(state_dir / "forgejo.pid", os.getpid(), "forgejo")
            write_service_identity(state_dir / "woodpecker.pid", os.getpid(), "woodpecker")
            env_text = (root / "etc/forge/forge.env").read_text(encoding="utf-8")
            volume_id = next(line.split("=", 1)[1] for line in env_text.splitlines() if line.startswith("FORGE_VOLUME_ID="))
            receipt = root / "var/lib/forge-setup/backup-last.json"
            status_mountinfo = base / "status.mountinfo"
            status_mountinfo.write_text(f"1 0 8:1 / {root / 'srv/scratch'} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
            status_env = {
                "FORGE_ENV_FILE": str(root / "etc/forge/forge.env"),
                "FORGE_STATE_DIR": str(state_dir),
                "FORGE_SCRATCH_MOUNT": str(root / "srv/scratch"),
                "FORGE_SCRATCH_MARKER": str(root / "srv/scratch/.forge-volume"),
                "FORGE_VOLUME_ID": volume_id,
                "FORGE_MOUNTINFO_FILE": str(status_mountinfo),
                "FORGE_BACKUP_RECEIPT": str(receipt),
                "FORGE_FORGEJO_DB": str(db_paths[0]),
                "FORGE_WOODPECKER_DB": str(db_paths[1]),
                "FORGE_NOW": "2026-12-26T01:00:00Z",
            }
            before_backup = run([str(script("forge-status"))], env=status_env)
            self.assertEqual(before_backup.returncode, 1, before_backup.stdout + before_backup.stderr)
            self.assertIn("overall=RED", before_backup.stdout)
            receipt.write_text(json.dumps({"status": "ok", "finished_at": "2026-12-26T00:00:00Z"}), encoding="utf-8")
            after_backup = run([str(script("forge-status"))], env=status_env)
            self.assertEqual(after_backup.returncode, 0, after_backup.stdout + after_backup.stderr)
            self.assertIn("backup: GREEN", after_backup.stdout)
            self.assertIn("overall=GREEN", after_backup.stdout)

    def test_operator_edit_sidecar_carries_configured_values_not_template_defaults(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            managed = root / "etc/forge/forge.env"
            edited = managed.read_text(encoding="utf-8")
            edited = edited.replace("FORGE_FORGEJO_PORT=8010", "FORGE_FORGEJO_PORT=19110")
            edited = edited.replace("FORGE_MEMORY_WOODPECKER_BYTES=536870912", "FORGE_MEMORY_WOODPECKER_BYTES=222222222")
            edited += "OPERATOR_LOCAL_EDIT=keepme\n"
            managed.write_text(edited, encoding="utf-8")
            reapplied = run(args + ["--apply"])
            self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
            sidecar = root / "etc/forge/forge.env.new"
            self.assertTrue(sidecar.is_file(), reapplied.stdout + reapplied.stderr)
            lines = set(sidecar.read_text(encoding="utf-8").splitlines())
            self.assertIn("FORGE_FORGEJO_PORT=19110", lines)
            self.assertIn("FORGE_MEMORY_WOODPECKER_BYTES=222222222", lines)
            self.assertNotIn("FORGE_FORGEJO_PORT=8010", lines)
            self.assertNotIn("FORGE_MEMORY_WOODPECKER_BYTES=536870912", lines)
            self.assertNotIn("OPERATOR_LOCAL_EDIT=keepme", lines)

    def test_operator_edit_after_install_is_kept_and_new_version_is_written_beside_it(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi")
            first = run(args + ["--apply"])
            self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
            managed = root / "etc/forge/forge.env"
            original = managed.read_text(encoding="utf-8")
            edited = original + "OPERATOR_LOCAL_EDIT=keepme\n"
            managed.write_text(edited, encoding="utf-8")
            changed_mode = 0o600
            os.chmod(managed, changed_mode)
            second = run(args + ["--apply"])
            self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
            self.assertEqual(managed.read_text(encoding="utf-8").splitlines()[-1], "OPERATOR_LOCAL_EDIT=keepme")
            self.assertEqual(managed.stat().st_mode & 0o777, changed_mode)
            sidecar = root / "etc/forge/forge.env.new"
            self.assertTrue(sidecar.is_file(), second.stdout + second.stderr)
            self.assertIn("KEEP-SIDE: /etc/forge/forge.env", second.stdout)
            side_text = sidecar.read_text(encoding="utf-8")
            self.assertIn("FORGE_HOST=kikin-kushi", side_text)
            self.assertNotIn("OPERATOR_LOCAL_EDIT", side_text)
            undo = run(args + ["--undo", "--apply"])
            self.assertEqual(undo.returncode, 0, undo.stderr + undo.stdout)
            self.assertIn("KEEP: file /etc/forge/forge.env", undo.stdout)
            self.assertTrue(managed.is_file(), "operator-edited file must survive undo")
            self.assertIn("OPERATOR_LOCAL_EDIT=keepme", managed.read_text(encoding="utf-8"))
            self.assertFalse(sidecar.exists())

    def test_undo_with_edited_forge_env_keeps_and_records_file_marker_and_volume_id_together(self):
        with tmpdir() as td:
            base = Path(td)
            for role, host in (("server", "kikin-kushi"), ("agent", "t480s")):
                root, home = self.make_root(base / role)
                args = self.base_args(root, home, host)
                applied = run(args + ["--apply"])
                self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
                env_file = root / "etc/forge/forge.env"
                original = env_file.read_text(encoding="utf-8")
                volume_id = next(line.split("=", 1)[1] for line in original.splitlines() if line.startswith("FORGE_VOLUME_ID="))
                edited = original.replace("FORGE_FORGEJO_PORT=8010", "FORGE_FORGEJO_PORT=19110")
                if role == "server":
                    edited = edited.replace("FORGE_GRPC_TAILNET_PORT=8222", "FORGE_GRPC_TAILNET_PORT=19222")
                else:
                    edited = edited.replace("FORGE_GRPC_TAILNET_PORT=8222", "FORGE_GRPC_TAILNET_PORT=19222")
                edited = edited.replace("FORGE_MEMORY_AGENT_BYTES=1610612736", "FORGE_MEMORY_AGENT_BYTES=400000000")
                env_file.write_text(edited, encoding="utf-8")
                marker = root / "srv/scratch/.forge-volume"
                marker_before = marker.read_text(encoding="utf-8").strip() if marker.is_file() else None
                undone = run(args + ["--undo", "--apply"])
                self.assertEqual(undone.returncode, 0, undone.stdout + undone.stderr)
                self.assertTrue(env_file.is_file(), "operator-edited forge.env must survive undo")
                self.assertIn("FORGE_FORGEJO_PORT=19110", env_file.read_text(encoding="utf-8"))
                self.assertIn("KEEP: file /etc/forge/forge.env was changed after installation; left in place and recorded as kept", undone.stdout)
                record = json.loads((root / "var/lib/forge-setup-kept.json").read_text(encoding="utf-8"))
                self.assertIn("/etc/forge/forge.env", record["entries"])
                self.assertIn("/etc/forge", record["entries"])
                self.assertEqual(record["entries"]["/etc/forge/forge.env"]["kind"], "file")
                if role == "server":
                    self.assertTrue(marker.is_file())
                    self.assertEqual(marker.read_text(encoding="utf-8").strip(), marker_before)
                    self.assertIn("KEEP: scratch volume marker /srv/scratch/.forge-volume kept together with FORGE_VOLUME_ID in /etc/forge/forge.env", undone.stdout)
                    self.assertNotIn("this is not the configured drive", undone.stdout + undone.stderr)
                reapplied = run(args + ["--apply"])
                self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
                self.assertIn("adopt kept file: /etc/forge/forge.env", reapplied.stdout)
                self.assertIn("FORGE_FORGEJO_PORT=19110", env_file.read_text(encoding="utf-8"))
                self.assertIn("FORGE_MEMORY_AGENT_BYTES=400000000", env_file.read_text(encoding="utf-8"))
                state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["ports"]["forgejo"], 19110)
                self.assertEqual(state["memory_limits"]["agent"], 400000000)
                self.assertEqual(next(line.split("=", 1)[1] for line in env_file.read_text(encoding="utf-8").splitlines() if line.startswith("FORGE_VOLUME_ID=")), volume_id)
                if role == "server":
                    self.assertEqual(marker.read_text(encoding="utf-8").strip(), marker_before)
                    self.assertIn("HTTP_PORT = 19110", (root / "etc/forgejo/app.ini").read_text(encoding="utf-8"))
                    self.assertIn("19222", (root / "etc/forge/agent-allowlist.txt").read_text(encoding="utf-8") if (root / "etc/forge/agent-allowlist.txt").exists() else "19222")
                else:
                    self.assertIn("WOODPECKER_SERVER=forge.test:19222", (root / "etc/woodpecker/agent.env").read_text(encoding="utf-8"))
                settled = run(args + ["--dry-run"])
                self.assertEqual(settled.returncode, 0, settled.stdout + settled.stderr)
                self.assertIn("PLAN: no changes; wanted state matches the recorded last run", settled.stdout)

            # A genuinely missing marker is reported as unverifiable, not as another drive.
            root2, home2 = self.make_root(base / "missing-mark")
            args2 = self.base_args(root2, home2, "kikin-kushi")
            self.assertEqual(run(args2 + ["--apply"]).returncode, 0)
            (root2 / "srv/scratch/.forge-volume").unlink()
            missing = run(args2 + ["--dry-run"])
            self.assertEqual(missing.returncode, 3, missing.stdout + missing.stderr)
            self.assertIn("identity cannot be verified", missing.stderr)
            self.assertNotIn("not the configured drive", missing.stderr)
            self.assertNotIn("this is not the configured drive", missing.stderr)

    def test_operator_home_option_is_gone_and_home_is_never_changed(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base, home_mode=0o750)
            args = self.base_args(root, home, "kikin-kushi")
            rejected = run(args + ["--operator-home", str(base / "elsewhere"), "--apply"])
            self.assertEqual(rejected.returncode, 2)
            self.assertIn("unrecognized arguments", rejected.stderr)
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
            self.assertEqual(home.stat().st_mode & 0o777, 0o750)
            self.assertEqual(home.stat().st_uid, os.getuid())
            os.chmod(home, 0o700)
            undo = run(args + ["--undo", "--apply"])
            self.assertEqual(undo.returncode, 0, undo.stderr + undo.stdout)
            self.assertEqual(home.stat().st_mode & 0o777, 0o700, "undo must never re-open the operator home")

    def test_operator_home_that_lets_service_users_in_refuses_before_changes(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base, home_mode=0o755)
            args = self.base_args(root, home, "kikin-kushi")
            before_passwd = (root / "etc/passwd").read_text(encoding="utf-8")
            result = run(args + ["--apply"])
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("REFUSED: operator home", result.stderr)
            self.assertIn("chmod o-rwx --", result.stderr)
            self.assertEqual(home.stat().st_mode & 0o777, 0o755)
            self.assertEqual((root / "etc/passwd").read_text(encoding="utf-8"), before_passwd)
            self.assertFalse((root / "var/lib/forge-setup/state.json").exists())
            self.assertFalse((root / "etc/cron.d/helmcortex-forge").exists())

    def test_server_setup_creates_restricted_backup_key_and_prints_target_line_without_touching_x230(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi") + ["--backup-client-address", "203.0.113.5"]
            result = run(args + ["--apply"])
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            private = root / "etc/forge/backup/id_ed25519"
            public = root / "etc/forge/backup/id_ed25519.pub"
            self.assertTrue(private.is_file())
            self.assertTrue(public.is_file())
            self.assertEqual(private.stat().st_mode & 0o777, 0o600)
            self.assertEqual(public.stat().st_mode & 0o777, 0o644)
            pub_parts = public.read_text(encoding="utf-8").split()
            self.assertEqual(pub_parts[0], "ssh-ed25519")
            self.assertIn("BACKUP TARGET LINE", result.stdout)
            expected_prefix = 'from="203.0.113.5",restrict,command="borg serve --restrict-to-path /mnt/ironwolf02/backups/forgejo-woodpecker --append-only" ssh-ed25519 '
            self.assertIn(expected_prefix + pub_parts[1] + " kikin-forge-backup", result.stdout)
            env_text = (root / "etc/forge/forge.env").read_text(encoding="utf-8")
            self.assertIn("FORGE_BACKUP_REPO=ssh://borgforge@x230/mnt/ironwolf02/backups/forgejo-woodpecker", env_text)
            undo = run(args + ["--undo", "--apply"])
            self.assertEqual(undo.returncode, 0, undo.stderr + undo.stdout)
            self.assertFalse(private.exists())
            self.assertFalse(public.exists())

    def test_apply_is_idempotent_and_undo_reverses_it(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi")
            first = run(args + ["--apply"])
            self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
            passwd = (root / "etc/passwd").read_text(encoding="utf-8")
            self.assertEqual(sum(1 for line in passwd.splitlines() if line.startswith("forgejo:")), 1)
            self.assertEqual(sum(1 for line in passwd.splitlines() if line.startswith("woodpecker:")), 1)
            self.assertFalse(any(line.startswith("woodpecker-agent:") for line in passwd.splitlines()))
            for name in ("forgejo", "woodpecker"):
                line = next(line for line in passwd.splitlines() if line.startswith(name + ":"))
                self.assertTrue(line.endswith(":/usr/sbin/nologin"), line)
                self.assertIn("/var/lib/" + name, line)
            group = (root / "etc/group").read_text(encoding="utf-8")
            self.assertIn("forgejo:x:", group)
            self.assertIn("woodpecker:x:", group)
            for rel in (
                "srv/scratch/forge/forgejo/data",
                "srv/scratch/forge/forgejo/repos",
                "srv/scratch/forge/forgejo/lfs",
                "srv/scratch/forge/woodpecker",
                "etc/forgejo/secrets",
                "etc/woodpecker/secrets",
                "usr/local/lib/forge-setup/bin/forge-root-setup",
                "usr/local/lib/forge-setup/bin/forge-install-pins",
                "usr/local/lib/forge-setup/manifest.ssv",
            ):
                self.assertTrue((root / rel).exists(), rel)
            self.assertEqual((root / "srv/scratch/forge/forgejo/data").stat().st_mode & 0o777, 0o700)
            self.assertEqual((root / "etc/forgejo/secrets").stat().st_mode & 0o777, 0o700)
            cron = (root / "etc/cron.d/helmcortex-forge").read_text(encoding="utf-8")
            self.assertIn("@reboot root /usr/local/lib/forge-setup/bin/forge-supervise --role forgejo", cron)
            self.assertIn("* * * * * root /usr/local/lib/forge-setup/bin/forge-supervise --role forgejo", cron)
            self.assertIn("--role woodpecker", cron)
            self.assertIn("forge-backup", cron)
            self.assertEqual(home.stat().st_mode & 0o777, 0o750)
            self.assertTrue((root / "var/lib/forge-setup/state.json").exists())

            second = run(args + ["--apply"])
            self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
            self.assertIn("nothing changed", second.stdout)
            self.assertNotIn("ACTION: ensure user", second.stdout)
            self.assertEqual(sum(1 for line in (root / "etc/passwd").read_text(encoding="utf-8").splitlines() if line.startswith("forgejo:")), 1)
            self.assertEqual((root / "etc/cron.d/helmcortex-forge").read_text(encoding="utf-8"), cron)

            undo = run(args + ["--undo", "--apply", "--purge-data"])
            self.assertEqual(undo.returncode, 0, undo.stderr + undo.stdout)
            passwd_after = (root / "etc/passwd").read_text(encoding="utf-8")
            self.assertNotIn("forgejo:", passwd_after)
            self.assertNotIn("woodpecker:", passwd_after)
            self.assertFalse((root / "etc/cron.d/helmcortex-forge").exists())
            self.assertFalse((root / "usr/local/lib/forge-setup/bin/forge-root-setup").exists())
            self.assertFalse((root / "srv/scratch/forge").exists())
            self.assertFalse((root / "etc/forgejo").exists())
            self.assertEqual(home.stat().st_mode & 0o777, 0o750)
            self.assertFalse((root / "var/lib/forge-setup/state.json").exists())

    def test_undo_is_byte_for_byte_and_reapply_accepts_kept_secrets_and_data(self):
        with tmpdir() as td:
            base = Path(td)
            # Clean server apply/undo with purge returns exactly to the starting tree.
            root, home = self.make_root(base / "clean")
            before = tree_snapshot(root)
            args = self.base_args(root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
            undone = run(args + ["--undo", "--purge-data", "--apply"])
            self.assertEqual(undone.returncode, 0, undone.stderr + undone.stdout)
            self.assertEqual(tree_diff(before, tree_snapshot(root)), [])
            self.assertFalse((root / "var/lib/forge-setup").exists())

            # First-start secrets and data are kept, named, and accepted by a later apply.
            root2, home2 = self.make_root(base / "secrets")
            args2 = self.base_args(root2, home2, "kikin-kushi")
            self.assertEqual(run(args2 + ["--apply"]).returncode, 0)
            secret_paths = (
                root2 / "etc/forgejo/secrets/secret_key",
                root2 / "etc/forgejo/secrets/internal_token",
                root2 / "etc/forgejo/secrets/oauth2_jwt_secret",
                root2 / "etc/forgejo/secrets/lfs_jwt_secret",
                root2 / "etc/woodpecker/secrets/woodpecker.env",
                root2 / "etc/forge/backup/borg.pass",
            )
            for path in secret_paths:
                path.write_text("SECRET=keep-me\n", encoding="utf-8")
                os.chmod(path, 0o600)
            undone2 = run(args2 + ["--undo", "--apply"])
            self.assertEqual(undone2.returncode, 0, undone2.stderr + undone2.stdout)
            for path in secret_paths:
                self.assertTrue(path.is_file(), f"undo deleted secret silently: {path}")
                rel = "/" + path.relative_to(root2).as_posix()
                self.assertIn("KEEP-SECRET: " + rel, undone2.stdout)
            self.assertIn("KEEP-DATA: /srv/scratch/forge", undone2.stdout)
            self.assertFalse((root2 / "var/lib/forge-setup").exists())
            self.assertFalse((root2 / "etc/forge/forge.env").exists())
            self.assertTrue((root2 / "srv/scratch/forge/forgejo/data").is_dir())
            reapplied = run(args2 + ["--apply"])
            self.assertEqual(reapplied.returncode, 0, reapplied.stderr + reapplied.stdout)
            for path in secret_paths:
                self.assertEqual(path.read_text(encoding="utf-8"), "SECRET=keep-me\n")
            self.assertTrue((root2 / "etc/forge/forge.env").is_file())

            # Data-only undo names the data and a later apply accepts it too.
            root3, home3 = self.make_root(base / "data")
            args3 = self.base_args(root3, home3, "kikin-kushi")
            self.assertEqual(run(args3 + ["--apply"]).returncode, 0)
            undone3 = run(args3 + ["--undo", "--apply"])
            self.assertEqual(undone3.returncode, 0, undone3.stderr + undone3.stdout)
            self.assertIn("KEEP-DATA: /srv/scratch/forge", undone3.stdout)
            self.assertFalse((root3 / "var/lib/forge-setup").exists())
            self.assertEqual(run(args3 + ["--apply"]).returncode, 0)

            # Agent role keeps its first-start secret, removes the state dir, and re-applies.
            root4, home4 = self.make_root(base / "agent")
            args4 = self.base_args(root4, home4, "t480s")
            self.assertEqual(run(args4 + ["--apply"]).returncode, 0)
            agent_secret = root4 / "etc/woodpecker/secrets/agent.env"
            agent_secret.write_text("WOODPECKER_AGENT_SECRET=keep-me\n", encoding="utf-8")
            os.chmod(agent_secret, 0o600)
            undone4 = run(args4 + ["--undo", "--apply"])
            self.assertEqual(undone4.returncode, 0, undone4.stderr + undone4.stdout)
            self.assertTrue(agent_secret.is_file())
            self.assertIn("KEEP-SECRET: /etc/woodpecker/secrets/agent.env", undone4.stdout)
            self.assertFalse((root4 / "var/lib/forge-setup").exists())
            self.assertEqual(run(args4 + ["--apply"]).returncode, 0)

    def test_agent_role_creates_only_agent_user(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            result = run(self.base_args(root, home, "t480s") + ["--apply"])
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            passwd = (root / "etc/passwd").read_text(encoding="utf-8")
            self.assertIn("woodpecker-agent:", passwd)
            self.assertNotIn("forgejo:", passwd)
            self.assertNotIn("woodpecker:", passwd.replace("woodpecker-agent:", ""))
            cron = (root / "etc/cron.d/helmcortex-forge").read_text(encoding="utf-8")
            self.assertIn("--role agent", cron)
            self.assertNotIn("--role forgejo", cron)
            self.assertNotIn("forge-backup", cron)
            self.assertTrue((root / "var/lib/forge-agent/workspace").is_dir())
            undo = run(self.base_args(root, home, "t480s") + ["--undo", "--apply"])
            self.assertEqual(undo.returncode, 0, undo.stderr + undo.stdout)
            self.assertNotIn("woodpecker-agent:", (root / "etc/passwd").read_text(encoding="utf-8"))


    def test_killing_apply_after_every_step_then_rerunning_finishes_for_server_and_agent(self):
        mod = self.load_root_setup_module()
        names = [
            "cleanup_stale_temp_files", "ensure_user", "ensure_dir", "ensure_volume_marker",
            "ensure_file", "ensure_backup_key", "ensure_agent_net", "ensure_start_gate",
            "ensure_cron", "ensure_cgroup", "print_backup_target_line",
        ]
        originals = {name: getattr(mod.Setup, name) for name in names}
        real_fsync = mod.os.fsync
        mod.os.fsync = lambda fd: None
        try:
            with tmpdir() as td:
                base = Path(td)
                for role, host in (("server", "kikin-kushi"), ("agent", "t480s")):
                    seed, _home = self.make_root(base / f"seed-{role}")
                    template = base / f"template-{role}"
                    shutil.copytree(seed, template)
                    def make_setup(root: Path):
                        return mod.Setup(root, role, host, True, "operator", True,
                                         "https://forge.test", "https://ci.test", "forge.test",
                                         None, "admin-test", "203.0.113.5")
                    # Count how many wrapped steps a clean apply performs.
                    probe_root = base / f"probe-{role}"
                    shutil.copytree(template, probe_root)
                    steps = {"n": 0}
                    def counting(name, orig):
                        def wrapper(self, *args, **kwargs):
                            result = orig(self, *args, **kwargs)
                            steps["n"] += 1
                            return result
                        return wrapper
                    for name in names:
                        setattr(mod.Setup, name, counting(name, originals[name]))
                    try:
                        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                            make_setup(probe_root).apply_all()
                    finally:
                        for name in names:
                            setattr(mod.Setup, name, originals[name])
                    def make_setup_dry(root: Path):
                        s = mod.Setup(root, role, host, False, "operator", True,
                                      "https://forge.test", "https://ci.test", "forge.test",
                                      None, "admin-test", "203.0.113.5")
                        return s.apply_all()
                    total = steps["n"] + 1  # plus the final record step
                    self.assertGreater(total, 10)
                    for target in range(1, total + 1):
                        iter_root = base / f"kill-{role}-{target}"
                        shutil.copytree(template, iter_root)
                        counter = {"n": 0}
                        def killing(name, orig):
                            def wrapper(self, *args, **kwargs):
                                result = orig(self, *args, **kwargs)
                                counter["n"] += 1
                                if counter["n"] == target:
                                    os._exit(23)
                                return result
                            return wrapper
                        for name in names:
                            setattr(mod.Setup, name, killing(name, originals[name]))
                        pid = os.fork()
                        if pid == 0:
                            try:
                                devnull = os.open(os.devnull, os.O_WRONLY)
                                os.dup2(devnull, 1)
                                os.dup2(devnull, 2)
                                make_setup(iter_root).apply_all()
                                counter["n"] += 1
                                if counter["n"] == target:
                                    os._exit(23)
                                os._exit(0)
                            except BaseException:
                                os._exit(1)
                        _, status = os.waitpid(pid, 0)
                        for name in names:
                            setattr(mod.Setup, name, originals[name])
                        self.assertTrue(os.WIFEXITED(status), f"{role} step {target} did not exit normally")
                        self.assertEqual(os.WEXITSTATUS(status), 23, f"{role} step {target} was not killed at that step")
                        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                            try:
                                rc = make_setup(iter_root).apply_all()
                            except SystemExit as exc:
                                rc = exc.code
                        self.assertEqual(rc, 0, f"{role} step {target} resume failed: {out.getvalue()}{err.getvalue()}")
                        with contextlib.redirect_stdout(io.StringIO()) as dry_out, contextlib.redirect_stderr(io.StringIO()) as dry_err:
                            try:
                                dry_rc = make_setup_dry(iter_root)
                            except SystemExit as exc:
                                dry_rc = exc.code
                        self.assertEqual(dry_rc, 0, f"{role} step {target} dry failed: {dry_out.getvalue()}{dry_err.getvalue()}")
                        self.assertIn("PLAN: no changes; wanted state matches the recorded last run", dry_out.getvalue(), f"{role} step {target}")
                        leftovers = [p for p in iter_root.rglob("*") if p.name.startswith((".forge-", ".forge-mark-")) and p.name != ".forge-volume"]
                        self.assertEqual(leftovers, [], f"{role} step {target} left temp files: {leftovers}")
                        self.assertEqual(list(iter_root.rglob("*.new")), [], f"{role} step {target} left sidecars")
                        state = json.loads((iter_root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                        self.assertEqual(state["ports"]["forgejo"], 8010)
                        for abs_path, meta in state["files"].items():
                            digest = meta.get("installed_sha256")
                            if digest:
                                self.assertEqual(hashlib.sha256((iter_root / abs_path.lstrip("/")).read_bytes()).hexdigest(), digest, f"{role} step {target} {abs_path}")
                        if role == "server":
                            self.assertIn("HTTP_PORT = 8010", (iter_root / "etc/forgejo/app.ini").read_text(encoding="utf-8"))
                            self.assertTrue((iter_root / "etc/forge/backup/id_ed25519").is_file())
                        else:
                            self.assertIn("WOODPECKER_SERVER=forge.test:8222", (iter_root / "etc/woodpecker/agent.env").read_text(encoding="utf-8"))
                        shutil.rmtree(iter_root)
        finally:
            mod.os.fsync = real_fsync
            for name in names:
                setattr(mod.Setup, name, originals[name])

    def test_unknown_or_older_state_record_is_refused_and_nothing_migrated(self):
        cases = [
            {"version": 1, "role": "server", "host": "kikin-kushi", "created_users": ["forgejo"], "files": {}, "tailnet_ports": [8220]},
            {"version": 0, "role": "server", "host": "kikin-kushi", "files": {}},
            {"version": 3, "role": "server", "host": "kikin-kushi", "files": {}},
            {"version": "2", "role": "server", "host": "kikin-kushi", "files": {}},
            {"role": "server", "host": "kikin-kushi", "files": {}},
        ]
        with tmpdir() as td:
            base = Path(td)
            for index, record in enumerate(cases):
                root, home = self.make_root(base / f"root-{index}")
                args = self.base_args(root, home, "kikin-kushi")
                state_path = root / "var/lib/forge-setup/state.json"
                state_path.parent.mkdir(parents=True, exist_ok=True)
                original = json.dumps(record, indent=2, sort_keys=True) + "\n"
                state_path.write_text(original, encoding="utf-8")
                before = tree_snapshot(root)
                for extra in (["--dry-run"], ["--apply"], ["--undo", "--apply"]):
                    refused = run(args + extra)
                    self.assertEqual(refused.returncode, 3, f"{record}: {extra}: {refused.stdout}{refused.stderr}")
                    self.assertIn("REFUSED", refused.stderr)
                    self.assertIn("version", refused.stderr)
                    self.assertIn("brings nothing over", refused.stderr)
                    self.assertEqual(tree_snapshot(root), before, f"{record}: {extra} changed files")
                    self.assertEqual(state_path.read_text(encoding="utf-8"), original)
            # A kept-path record with an unknown schema is refused the same way.
            root, home = self.make_root(base / "kept")
            args = self.base_args(root, home, "kikin-kushi")
            kept = root / "var/lib/forge-setup-kept.json"
            kept.write_text(json.dumps({"schema": "forge.kept-paths.v0", "entries": {}}) + "\n", encoding="utf-8")
            before = tree_snapshot(root)
            refused = run(args + ["--apply"])
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("unknown schema", refused.stderr)
            self.assertIn("brings nothing over", refused.stderr)
            self.assertEqual(tree_snapshot(root), before)

    def test_sidecar_exact_content_is_adopted_as_own_after_lost_record_or_kill(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = self.make_root(base)
            args = self.base_args(root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            managed = root / "etc/forge/forge.env"
            edited = managed.read_text(encoding="utf-8") + "OPERATOR_LOCAL_EDIT=keepme\n"
            managed.write_text(edited, encoding="utf-8")
            wrote = run(args + ["--apply"])
            self.assertEqual(wrote.returncode, 0, wrote.stdout + wrote.stderr)
            sidecar = root / "etc/forge/forge.env.new"
            self.assertTrue(sidecar.is_file())
            side_bytes = sidecar.read_bytes()
            # Simulate a kill after the sidecar file was written but before its record was saved.
            state_path = root / "var/lib/forge-setup/state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state.get("sidecars", {}).pop("/etc/forge/forge.env.new", None)
            state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            dry = run(args + ["--dry-run"])
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("PLAN: record own side-by-side file /etc/forge/forge.env.new", dry.stdout)
            adopted = run(args + ["--apply"])
            self.assertEqual(adopted.returncode, 0, adopted.stdout + adopted.stderr)
            self.assertEqual(sidecar.read_bytes(), side_bytes)
            state2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("/etc/forge/forge.env.new", state2["sidecars"])
            settled = run(args + ["--dry-run"])
            self.assertEqual(settled.returncode, 0, settled.stdout + settled.stderr)
            self.assertIn("PLAN: no changes; wanted state matches the recorded last run", settled.stdout)
            # A foreign sidecar with different content is still refused before any change.
            state2["sidecars"].pop("/etc/forge/forge.env.new", None)
            state_path.write_text(json.dumps(state2, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            sidecar.write_text("not the wanted content\n", encoding="utf-8")
            before = tree_snapshot(root)
            refused = run(args + ["--apply"])
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("side-by-side file /etc/forge/forge.env.new already exists and was not created by this setup", refused.stderr)
            self.assertEqual(tree_snapshot(root), before)


class ProcessIdentityTests(unittest.TestCase):
    def test_pid_file_naming_an_unrelated_live_process_is_never_believed_or_signalled(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base / "root")
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            fake_sup = make_fake_supervisor(base / "root")
            ctl_env = fixture_ctl_env(root, fake_sup)
            ctl = str(script("forge-ctl"))
            state_dir = root / "run/forge"
            state_dir.mkdir(parents=True, exist_ok=True)
            victim = subprocess.Popen(["sleep", "120"])
            try:
                for name in ("forgejo.pid", "forgejo.supervisor.pid"):
                    (state_dir / name).write_text(f"{victim.pid}\n", encoding="utf-8")
                    (state_dir / f"{name}.identity.json").unlink(missing_ok=True)
                # A forged identity record with the wrong start time is not believed either.
                forged = {
                    "schema": "forge.process.v1",
                    "role": "forgejo",
                    "kind": "service",
                    "pid": victim.pid,
                    "start_time": "0",
                    "uid": os.geteuid(),
                    "cmdline": ["sleep", "120"],
                }
                (state_dir / "forgejo.pid.identity.json").write_text(json.dumps(forged) + "\n", encoding="utf-8")
                (state_dir / "forgejo.supervisor.pid.identity.json").write_text(json.dumps({**forged, "kind": "supervisor"}) + "\n", encoding="utf-8")
                # Point 1 question: setup does not believe the unrelated process is the running service.
                SettingsTests.replace_env_values(SettingsTests(), root / "etc/forge/forge.env", {"FORGE_MEMORY_FORGEJO_BYTES": "444444444"})
                dry = run(args + ["--dry-run"], env=ctl_env)
                self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
                self.assertIn("PLAN: leave service forgejo stopped", dry.stdout)
                self.assertNotIn("refuse: running service", dry.stdout)
                # Status does not report the unrelated process as the service.
                status_env = {
                    "FORGE_ENV_FILE": str(root / "etc/forge/forge.env"),
                    "FORGE_STATE_DIR": str(state_dir),
                    "FORGE_BACKUP_RECEIPT": str(root / "var/lib/forge-setup/backup-last.json"),
                    "FORGE_MOUNTINFO_FILE": str(root / "proc/self/mountinfo"),
                    "FORGE_SCRATCH_MOUNT": str(root / "srv/scratch"),
                    "FORGE_SCRATCH_MARKER": str(root / "srv/scratch/.forge-volume"),
                }
                status = run([str(script("forge-status"))], env=status_env)
                self.assertIn("forgejo: RED (stale or unverified pid file", status.stdout)
                # forge-ctl stop never signals the unrelated process.
                stopped = run([ctl, "stop", "--role", "forgejo"], env=ctl_env)
                self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                self.assertIn("does not match a running forgejo process", stopped.stderr)
                time.sleep(0.2)
                self.assertIsNone(victim.poll(), "forge-ctl sent a signal to an unrelated process")
                self.assertFalse((state_dir / "forgejo.pid").exists())
                self.assertFalse((state_dir / "forgejo.supervisor.pid").exists())
                # A real supervisor identity written for this process is believed and can be stopped.
                started = run([ctl, "start", "--role", "forgejo"], env=ctl_env)
                self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                pid_file = state_dir / "forgejo.pid"
                self.assertTrue(pid_file.is_file())
                stopped_real = run([ctl, "stop", "--role", "forgejo"], env=ctl_env)
                self.assertEqual(stopped_real.returncode, 0, stopped_real.stdout + stopped_real.stderr)
                self.assertIsNone(victim.poll())
            finally:
                if victim.poll() is None:
                    victim.kill()
                    victim.wait()

    def test_ctl_opens_pidfd_before_identity_check_and_signals_only_through_it(self):
        with tmpdir() as td:
            base = Path(td)
            loader = importlib.machinery.SourceFileLoader("forge_ctl_pidfd_test", str(script("forge-ctl")))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            child = subprocess.Popen(["sleep", "120"])
            pid_file = base / "forgejo.pid"
            write_service_identity(pid_file, child.pid, "forgejo", "service")
            events = []
            real_pidfd_open = mod.os.pidfd_open
            real_identity = mod.process_identity
            real_kill = mod.os.kill
            real_send = mod.signal.pidfd_send_signal

            def traced_open(pid):
                events.append(("pidfd_open", pid))
                return real_pidfd_open(pid)

            def traced_identity(pid):
                events.append(("identity", pid))
                return real_identity(pid)

            handles = []
            try:
                mod.os.pidfd_open = traced_open
                mod.process_identity = traced_identity
                handles = mod.open_verified_handles([(pid_file, "forgejo", "service")])
                self.assertEqual(len(handles), 1)
                self.assertEqual(events[0], ("pidfd_open", child.pid))
                self.assertIn(("identity", child.pid), events)
                self.assertLess(events.index(("pidfd_open", child.pid)), events.index(("identity", child.pid)))
                handle = handles[0]
                self.assertEqual(handle[0], child.pid)
                sent = []

                def fake_send(fd, sig):
                    sent.append((fd, sig))

                def forbidden_kill(*_args, **_kwargs):
                    raise AssertionError("forge-ctl used os.kill instead of the pidfd")

                mod.signal.pidfd_send_signal = fake_send
                mod.os.kill = forbidden_kill
                mod.send_verified_signal(handle, signal.SIGTERM)
                self.assertEqual(sent, [(handle[1], signal.SIGTERM)])
                # The pidfd is opened before the identity check, and a mismatch returns no handle.
                events.clear()

                def mismatch_identity(pid):
                    events.append(("identity", pid))
                    return {
                        "pid": pid, "start_time": "0", "uid": os.geteuid(), "cmdline": ["sleep", "120"],
                    }

                mod.process_identity = mismatch_identity
                mismatched = mod.open_verified_handles([(pid_file, "forgejo", "service")])
                self.assertEqual(mismatched, [])
                self.assertEqual([event[0] for event in events[:2]], ["pidfd_open", "identity"])
                mod.process_identity = real_identity
                mod.signal.pidfd_send_signal = real_send
                mod.close_handles(handles)
                handles = mod.open_verified_handles([(pid_file, "forgejo", "service")])
                self.assertEqual(len(handles), 1)
                mod.send_verified_signal(handles[0], 0)
            finally:
                mod.close_handles(handles)
                mod.os.pidfd_open = real_pidfd_open
                mod.process_identity = real_identity
                mod.os.kill = real_kill
                mod.signal.pidfd_send_signal = real_send
                if child.poll() is None:
                    child.kill()
                    child.wait()


class VolumeAndStorageTests(unittest.TestCase):
    def test_volume_check_refuses_unmounted_or_wrong_marker(self):
        with tmpdir() as td:
            base = Path(td)
            scratch = base / "scratch"
            scratch.mkdir()
            mountinfo = base / "mountinfo"
            mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
            marker = scratch / ".forge-volume"
            marker.write_text("forge-scratch-v1\n", encoding="utf-8")
            env = {"FORGE_MOUNTINFO_FILE": str(mountinfo)}
            ok = run([str(script("forge-volume-check")), "--mount", str(scratch)], env=env)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            marker.write_text("wrong\n", encoding="utf-8")
            bad = run([str(script("forge-volume-check")), "--mount", str(scratch)], env=env)
            self.assertEqual(bad.returncode, 4)
            self.assertIn("marker", bad.stderr)

            missing_scratch = base / "empty-scratch"
            mountinfo.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n", encoding="utf-8")
            unmounted = run([str(script("forge-volume-check")), "--mount", str(missing_scratch)], env=env)
            self.assertEqual(unmounted.returncode, 3)
            self.assertIn("not a mounted filesystem", unmounted.stderr)
            self.assertFalse(missing_scratch.exists())

            # Another drive at the same mountpoint with a different random mark is refused.
            mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
            marker.write_text("a" * 32 + "\n", encoding="utf-8")
            good_mark = run([str(script("forge-volume-check")), "--mount", str(scratch), "--expect", "a" * 32], env=env)
            self.assertEqual(good_mark.returncode, 0, good_mark.stderr)
            other_drive = run([str(script("forge-volume-check")), "--mount", str(scratch), "--expect", "b" * 32], env=env)
            self.assertEqual(other_drive.returncode, 4)
            self.assertIn("marker", other_drive.stderr)

            # A nearly full drive is reported as low free space before services or backup proceed.
            low_space = run([str(script("forge-volume-check")), "--mount", str(scratch), "--expect", "a" * 32, "--min-free-bytes", "999999999999999999"], env=env)
            self.assertEqual(low_space.returncode, 6)
            self.assertIn("bytes free", low_space.stderr)

    def test_refuses_server_apply_when_scratch_unmounted_before_any_mutation(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base, mounted=False)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            before_passwd = (root / "etc/passwd").read_text(encoding="utf-8")
            before_home = home.stat().st_mode & 0o777
            result = run(args + ["--apply"])
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("not mounted", result.stderr)
            self.assertFalse((root / "srv/scratch/forge").exists())
            self.assertEqual((root / "etc/passwd").read_text(encoding="utf-8"), before_passwd)
            self.assertEqual(home.stat().st_mode & 0o777, before_home)
            self.assertFalse((root / "var/lib/forge-setup/state.json").exists())
            self.assertFalse((root / "etc/cron.d/helmcortex-forge").exists())

    def test_state_is_written_before_each_step_and_interrupted_apply_can_be_retried_and_undone(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            spec = importlib.util.spec_from_loader("forge_root_setup_mod", importlib.machinery.SourceFileLoader("forge_root_setup_mod", str(script("forge-root-setup"))))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            setup = mod.Setup(root, "server", "kikin-kushi", True, "operator", True,
                              "https://forge.test", "https://ci.test", "forge.test", None, "admin-test")
            original_add = setup.fixture_add_user
            observed = {}

            def checked_add(name, user_home):
                state_path = root / "var/lib/forge-setup/state.json"
                observed["state_before_add"] = state_path.is_file()
                if state_path.is_file():
                    observed["recorded_before_add"] = name in json.loads(state_path.read_text(encoding="utf-8"))["created_users"]
                original_add(name, user_home)

            setup.fixture_add_user = checked_add
            original_templates = setup.install_templates

            def fail_late():
                state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                observed["state_mid_run"] = state
                raise RuntimeError("simulated stop before templates")

            setup.install_templates = fail_late
            with self.assertRaises(RuntimeError):
                setup.apply_all()
            self.assertTrue(observed.get("state_before_add"), "state must be written before user creation")
            self.assertTrue(observed.get("recorded_before_add"), "user must be recorded in state before creation")
            mid = observed["state_mid_run"]
            self.assertIn("forgejo", mid["created_users"])
            self.assertIn("/srv/scratch/forge/forgejo/data", mid["created_dirs"])
            self.assertIn("/usr/local/lib/forge-setup/bin/forge-root-setup", mid["files"])
            self.assertFalse((root / "etc/cron.d/helmcortex-forge").exists())

            # A retry knows the first run: it completes without duplicating and undo removes everything.
            retry = run(args + ["--apply"])
            self.assertEqual(retry.returncode, 0, retry.stderr + retry.stdout)
            passwd = (root / "etc/passwd").read_text(encoding="utf-8")
            self.assertEqual(sum(1 for line in passwd.splitlines() if line.startswith("forgejo:")), 1)
            self.assertTrue((root / "etc/cron.d/helmcortex-forge").is_file())
            final_state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
            self.assertIn("forgejo", final_state["created_users"])
            self.assertIn("/etc/cron.d/helmcortex-forge", final_state["files"])
            self.assertIn("/srv/scratch/forge/forgejo/data", final_state["created_dirs"])
            undo = run(args + ["--undo", "--apply", "--purge-data"])
            self.assertEqual(undo.returncode, 0, undo.stderr + undo.stdout)
            self.assertNotIn("forgejo:", (root / "etc/passwd").read_text(encoding="utf-8"))
            self.assertFalse((root / "etc/cron.d/helmcortex-forge").exists())
            self.assertFalse((root / "usr/local/lib/forge-setup/bin/forge-backup").exists())
            self.assertFalse((root / "etc/forge/forge.env").exists())
            self.assertFalse((root / "var/lib/forge-setup/state.json").exists())

    def test_root_setup_refuses_server_apply_when_scratch_unmounted(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base, mounted=False)
            result = run([str(script("forge-root-setup")), "--root", str(root), "--host", "kikin-kushi", "--operator", "operator", "--apply"])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("not mounted", result.stderr)
            self.assertFalse((root / "srv/scratch/forge").exists())

    def test_root_setup_writes_a_random_volume_mark_to_drive_and_settings_and_refuses_another_drive(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
            marker = root / "srv/scratch/.forge-volume"
            mark = marker.read_text(encoding="utf-8").strip()
            self.assertEqual(len(mark), 32)
            self.assertNotEqual(mark, "forge-scratch-v1")
            self.assertTrue(all(ch in "0123456789abcdef" for ch in mark))
            for rel in ("etc/forge/volume.env", "etc/forge/forge.env"):
                text = (root / rel).read_text(encoding="utf-8")
                self.assertIn("FORGE_VOLUME_ID=" + mark, text)
            again = run(args + ["--apply"])
            self.assertEqual(again.returncode, 0, again.stderr + again.stdout)
            self.assertEqual(marker.read_text(encoding="utf-8").strip(), mark)
            # Put a different drive's mark at the same mountpoint: refuse before any change.
            marker.write_text("c" * 32 + "\n", encoding="utf-8")
            wrong = run(args + ["--apply"])
            self.assertEqual(wrong.returncode, 3, wrong.stdout + wrong.stderr)
            self.assertIn("random mark", wrong.stderr)
            self.assertEqual(marker.read_text(encoding="utf-8").strip(), "c" * 32)

    def test_root_setup_installs_mounted_volume_and_renders_common_env(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            result = run([str(script("forge-root-setup")), "--root", str(root), "--host", "kikin-kushi", "--operator", "operator", "--forge-origin", "https://forge.test", "--woodpecker-origin", "https://ci.test", "--grpc-host", "forge.test", "--apply"])
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            env_text = (root / "etc/forge/forge.env").read_text(encoding="utf-8")
            self.assertIn("FORGE_FORGEJO_PORT=8010", env_text)
            self.assertIn("FORGE_WOODPECKER_PORT=8011", env_text)
            self.assertIn("FORGE_GRPC_PORT=8012", env_text)
            self.assertIn("FORGE_ALERT_SPOOL=" + str(home) + "/.local/state/helmcortex-notifications/spool", env_text)
            self.assertIn("FORGE_BACKUP_REPO=ssh://borgforge@x230/mnt/ironwolf02/backups/forgejo-woodpecker", env_text)
            self.assertIn("FORGE_BACKUP_SSH_KEY=/etc/forge/backup/id_ed25519", env_text)
            self.assertIn("FORGE_BACKUP_KNOWN_HOSTS=/etc/forge/backup/known_hosts", env_text)
            self.assertTrue((root / "etc/forge/volume.env").is_file())

    def test_min_free_bytes_from_config_is_read_by_every_program_through_one_shared_reader(self):
        with tmpdir() as td:
            base = Path(td)
            scratch = base / "scratch"
            scratch.mkdir()
            (scratch / ".forge-volume").write_text("forge-scratch-v1\n", encoding="utf-8")
            mountinfo = base / "mountinfo"
            mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
            env_file = base / "forge.env"
            env_file.write_text("FORGE_MIN_FREE_BYTES=999999999999999\n", encoding="utf-8")
            # Direct checker reads the configured limit.
            direct = run([str(script("forge-volume-check")), "--mount", str(scratch)], env={
                "FORGE_ENV_FILE": str(env_file),
                "FORGE_MOUNTINFO_FILE": str(mountinfo),
            })
            self.assertEqual(direct.returncode, 6, direct.stdout + direct.stderr)
            self.assertIn("minimum 999999999999999", direct.stderr)
            # Backup refuses at the volume check and records a failed receipt.
            backup_env = BackupRestoreTests().make_backup_fixture(base / "backup")
            backup_env["FORGE_ENV_FILE"] = str(env_file)
            backup = run([str(script("forge-backup"))], env=backup_env)
            self.assertNotEqual(backup.returncode, 0, backup.stdout + backup.stderr)
            self.assertIn("minimum 999999999999999", backup.stderr)
            backup_receipt = json.loads((Path(backup_env["FORGE_BACKUP_RECEIPT"])).read_text(encoding="utf-8"))
            self.assertEqual(backup_receipt["status"], "failed")
            # Status reports the volume red with the configured limit.
            (base / "status").mkdir()
            status_env = StatusTests().fixture(base / "status", {"status": "ok", "finished_at": "2026-12-25T12:00:00Z"})
            Path(status_env["FORGE_ENV_FILE"]).write_text(
                Path(status_env["FORGE_ENV_FILE"]).read_text(encoding="utf-8") + "FORGE_MIN_FREE_BYTES=999999999999999\n",
                encoding="utf-8",
            )
            status = run([str(script("forge-status"))], env=status_env)
            self.assertEqual(status.returncode, 1, status.stdout + status.stderr)
            self.assertIn("volume: RED", status.stdout)
            self.assertIn("minimum 999999999999999", status.stdout)
            self.assertIn("overall=RED", status.stdout)
            # Supervisor refuses to start the service when the configured limit is not met.
            (base / "supervisor").mkdir()
            sup_env, _scratch, _mountinfo, _db_dir = SupervisionTests().make_supervisor_fixture(base / "supervisor")
            sup_env["FORGE_ENV_FILE"] = str(env_file)
            sup_env["FORGE_SERVICE_BINARY"] = str(base / "fake-service")
            Path(sup_env["FORGE_SERVICE_BINARY"]).write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(sup_env["FORGE_SERVICE_BINARY"], 0o755)
            sup = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=sup_env)
            self.assertEqual(sup.returncode, 3, sup.stdout + sup.stderr)
            self.assertIn("999999999999999", sup.stderr)
            self.assertFalse((base / "supervisor/run/forgejo.pid").exists())
            # The limit is read in one shared helper in every script, not reimplemented per caller.
            for name in ("forge-volume-check", "forge-supervise", "forge-backup", "forge-status"):
                text = script(name).read_text(encoding="utf-8")
                self.assertIn("forge_common", text, name)
            common = ROOT / "all/.local/bin/forge_common.py"
            self.assertTrue(common.is_file())

    def test_db_check_accepts_good_sqlite_and_refuses_corrupt(self):
        with tmpdir() as td:
            base = Path(td)
            good = base / "good.db"
            conn = sqlite3.connect(good)
            conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
            conn.execute("INSERT INTO t (v) VALUES ('ok')")
            conn.commit()
            conn.close()
            result = run([str(script("forge-db-check")), "--db", str(good), "--require-existing"])
            self.assertEqual(result.returncode, 0, result.stderr)
            corrupt = base / "corrupt.db"
            corrupt.write_bytes(b"this is not a sqlite database" * 100)
            bad = run([str(script("forge-db-check")), "--db", str(corrupt), "--require-existing"])
            self.assertEqual(bad.returncode, 5)
            self.assertIn("REFUSED", bad.stderr)
            missing = run([str(script("forge-db-check")), "--db", str(base / "missing.db"), "--require-existing"])
            self.assertEqual(missing.returncode, 5)
            zero = base / "zero.db"
            zero.write_bytes(b"")
            empty_zero = run([str(script("forge-db-check")), "--db", str(zero), "--require-existing"])
            self.assertEqual(empty_zero.returncode, 5)
            self.assertIn("empty database", empty_zero.stderr)
            no_tables = base / "notables.db"
            conn = sqlite3.connect(no_tables)
            conn.close()
            empty_tables = run([str(script("forge-db-check")), "--db", str(no_tables), "--require-existing"])
            self.assertEqual(empty_tables.returncode, 5)
            self.assertIn("empty database", empty_tables.stderr)


class SecretsAndAlertTests(unittest.TestCase):
    def test_first_start_secrets_are_0600_idempotent_and_never_printed(self):
        with tmpdir() as td:
            base = Path(td)
            expected_keys = {
                "woodpecker": ["WOODPECKER_AGENT_SECRET", "WOODPECKER_FORGEJO_SECRET", "WOODPECKER_GRPC_SECRET"],
                "agent": ["WOODPECKER_AGENT_SECRET"],
                "backup": [],
            }
            for role in ("woodpecker", "agent", "backup"):
                directory = base / role
                result = run([str(script("forge-secrets-init")), "--role", role, "--secrets-dir", str(directory)])
                self.assertEqual(result.returncode, 0, result.stderr)
                files = [p for p in directory.iterdir() if p.is_file()]
                self.assertEqual(len(files), 1, files)
                path = files[0]
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
                content = path.read_text(encoding="utf-8")
                if role == "backup":
                    self.assertGreaterEqual(len(content.strip()), 32)
                    self.assertNotIn(content.strip(), result.stdout)
                else:
                    for key in expected_keys[role]:
                        self.assertIn(key + "=", content)
                        value = next(line.split("=", 1)[1] for line in content.splitlines() if line.startswith(key + "="))
                        self.assertGreaterEqual(len(value), 32)
                        self.assertNotIn(value, result.stdout)
                before = path.read_bytes()
                again = run([str(script("forge-secrets-init")), "--role", role, "--secrets-dir", str(directory)])
                self.assertEqual(again.returncode, 0)
                self.assertEqual(path.read_bytes(), before)
                self.assertIn("already present", again.stdout)

    def test_forgejo_secrets_are_one_file_each_in_the_form_forgejo_accepts(self):
        names = {"secret_key", "internal_token", "oauth2_jwt_secret", "lfs_jwt_secret"}
        with tmpdir() as td:
            directory = Path(td) / "forgejo"
            command = [str(script("forge-secrets-init")), "--role", "forgejo", "--secrets-dir", str(directory)]
            first = run(command)
            self.assertEqual(first.returncode, 0, first.stderr)
            values = {p.name: p.read_text(encoding="utf-8") for p in directory.iterdir()}
            self.assertEqual(set(values), names)
            self.assertEqual(len(set(values.values())), 4)
            for name, value in values.items():
                self.assertEqual((directory / name).stat().st_mode & 0o777, 0o600)
                self.assertEqual(value, value.strip())
                self.assertNotIn(value, first.stdout + first.stderr)
            for name in ("oauth2_jwt_secret", "lfs_jwt_secret"):
                self.assertRegex(values[name], r"\A[A-Za-z0-9_-]{43}\Z")
            # An interrupted first run is completed without touching what exists.
            (directory / "lfs_jwt_secret").unlink()
            self.assertEqual(run(command).returncode, 0)
            for name in names - {"lfs_jwt_secret"}:
                self.assertEqual((directory / name).read_text(encoding="utf-8"), values[name])
            self.assertTrue((directory / "lfs_jwt_secret").is_file())
            (directory / "secret_key").unlink()
            (directory / "secret_key").symlink_to(directory / "elsewhere")
            self.assertEqual(run(command).returncode, 2)
            self.assertFalse((directory / "elsewhere").exists())
        # Every generated file is named in app.ini, kept on undo and known to the supervisor.
        ini = (ROOT / "all/.local/share/dotcortex/forge/templates/forgejo.app.ini").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r"_URI = file:/etc/forgejo/secrets/(\w+)", ini)), names)
        setup = script("forge-root-setup").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'"/etc/forgejo/secrets/(\w+)"', setup)), names)

    SECRET_FILES = {
        "forgejo": ("secret_key", "internal_token", "oauth2_jwt_secret", "lfs_jwt_secret"),
        "woodpecker": ("woodpecker.env",),
        "agent": ("agent.env",),
        "backup": ("borg.pass",),
    }

    def test_empty_secret_is_made_again_and_a_cut_off_one_is_refused_and_kept(self):
        for role, names in self.SECRET_FILES.items():
            for name in names:
                with self.subTest(role=role, name=name), tmpdir() as td:
                    path = Path(td) / name
                    command = [str(script("forge-secrets-init")), "--role", role, "--secrets-dir", td]
                    self.assertEqual(run(command).returncode, 0)
                    whole = path.read_text(encoding="utf-8")
                    others = {n: (Path(td) / n).read_text(encoding="utf-8") for n in names if n != name}
                    path.write_text("", encoding="utf-8")
                    repaired = run(command)
                    self.assertEqual(repaired.returncode, 0, repaired.stderr)
                    again = path.read_text(encoding="utf-8")
                    self.assertEqual(len(again), len(whole))
                    self.assertNotEqual(again, whole)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    for other, value in others.items():
                        self.assertEqual((Path(td) / other).read_text(encoding="utf-8"), value)
                    for damaged in (whole[:10], whole[:-1] if whole.endswith("\n") else whole[:-3], "\0" * len(whole)):
                        path.write_text(damaged, encoding="utf-8")
                        refused = run(command)
                        self.assertEqual(refused.returncode, 2, refused.stdout)
                        self.assertIn(str(path), refused.stderr)
                        self.assertNotIn(damaged, refused.stdout + refused.stderr)
                        self.assertEqual(path.read_text(encoding="utf-8"), damaged, "a damaged secret is never overwritten")

    def test_operator_values_stay_and_a_missing_setting_is_added(self):
        with tmpdir() as td:
            env_file = Path(td) / "woodpecker.env"
            kept = "WOODPECKER_AGENT_SECRET=" + "a" * 64 + "\nWOODPECKER_FORGEJO_SECRET=gto_" + "b" * 52 + "\n"
            env_file.write_text(kept, encoding="utf-8")
            result = run([str(script("forge-secrets-init")), "--role", "woodpecker", "--secrets-dir", td])
            self.assertEqual(result.returncode, 0, result.stderr)
            text = env_file.read_text(encoding="utf-8")
            self.assertTrue(text.startswith(kept))
            self.assertRegex(text[len(kept):], r"\AWOODPECKER_GRPC_SECRET=[0-9a-f]{64}\n\Z")
            passphrase = Path(td) / "borg.pass"
            passphrase.write_text("correct horse battery staple of mine\n", encoding="utf-8")
            self.assertEqual(run([str(script("forge-secrets-init")), "--role", "backup", "--secrets-dir", td]).returncode, 0)
            self.assertEqual(passphrase.read_text(encoding="utf-8"), "correct horse battery staple of mine\n")

    def test_crash_while_writing_leaves_no_half_secret_behind(self):
        with tmpdir() as td:
            code = (
                "import importlib.machinery, importlib.util, os, sys\n"
                "loader = importlib.machinery.SourceFileLoader('si', sys.argv[1])\n"
                "spec = importlib.util.spec_from_loader('si', loader)\n"
                "mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)\n"
                "os.fsync = lambda fd: os._exit(9)\n"
                "mod.main(['x', '--role', 'forgejo', '--secrets-dir', sys.argv[2]])\n"
            )
            crashed = run([sys.executable, "-c", code, str(script("forge-secrets-init")), td])
            self.assertEqual(crashed.returncode, 9, crashed.stderr)
            names = set(self.SECRET_FILES["forgejo"])
            self.assertFalse(names & {p.name for p in Path(td).iterdir()}, "a name appears only once its secret is complete")
            result = run([str(script("forge-secrets-init")), "--role", "forgejo", "--secrets-dir", td])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual({p.name for p in Path(td).iterdir()}, names, "the leftover of the crash is gone")

    def test_folder_and_files_go_to_the_service_user(self):
        from unittest import mock
        loader = importlib.machinery.SourceFileLoader("forge_secrets_init", str(script("forge-secrets-init")))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader("forge_secrets_init", loader))
        loader.exec_module(module)
        with tmpdir() as td:
            directory = Path(td) / "new"
            owned = []
            with mock.patch.object(module.os, "geteuid", return_value=0), \
                    mock.patch.object(module.pwd, "getpwnam", return_value=types.SimpleNamespace(pw_uid=4321, pw_gid=4322)), \
                    mock.patch.object(module.os, "fchown", side_effect=lambda fd, uid, gid: owned.append((os.readlink(f"/proc/self/fd/{fd}"), uid, gid))), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(module.main(["x", "--role", "woodpecker", "--owner", "woodpecker", "--secrets-dir", str(directory)]), 0)
            self.assertIn((str(directory), 4321, 4322), owned)
            self.assertEqual(len(owned), 2, owned)

    def test_alert_publishes_schema_event_atomically(self):
        with tmpdir() as td:
            base = Path(td)
            spool = base / "spool"
            result = run([str(script("forge-alert")), "--spool", str(spool), "--audience", "operator-test", "--kind", "volume_lost", "--severity", "critical", "--title", "Scratch volume lost", "--body", "Forgejo and Woodpecker stopped", "--payload-json", json.dumps({"host": "kikin-kushi"})])
            self.assertEqual(result.returncode, 0, result.stderr)
            files = list(spool.iterdir())
            self.assertEqual(len(files), 1)
            path = files[0]
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(path.name.startswith("forge_services-"))
            self.assertFalse(any(p.name.startswith(".tmp-") for p in spool.iterdir()))
            event = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(event["schema"], "helmcortex.notification.v1")
            self.assertEqual(event["source"], "forge_services")
            self.assertEqual(event["kind"], "volume_lost")
            self.assertEqual(event["severity"], "critical")
            self.assertEqual(event["audience"], ["operator-test"])
            self.assertEqual(event["payload"], {"host": "kikin-kushi"})
            self.assertIn("occurred_at", event)


class StatusTests(unittest.TestCase):
    def fixture(self, base: Path, receipt: dict | None, now: str = "2026-12-26T00:00:00Z"):
        scratch = base / "scratch"
        scratch.mkdir(exist_ok=True)
        (scratch / ".forge-volume").write_text("forge-scratch-v1\n", encoding="utf-8")
        mountinfo = base / "mountinfo"
        mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
        state = base / "run"
        state.mkdir(exist_ok=True)
        write_service_identity(state / "forgejo.pid", os.getpid(), "forgejo")
        write_service_identity(state / "woodpecker.pid", os.getpid(), "woodpecker")
        db_dir = base / "data"
        db_dir.mkdir(exist_ok=True)
        for name in ("forgejo.db", "woodpecker.db"):
            conn = sqlite3.connect(db_dir / name)
            conn.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER)")
            conn.commit()
            conn.close()
        receipt_path = base / "backup-last.json"
        if receipt is not None:
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
        env_file = base / "forge.env"
        env_file.write_text(
            "FORGE_ROLE=server\nFORGE_HOST=kikin-kushi\n" +
            f"FORGE_FORGEJO_DB={db_dir / 'forgejo.db'}\n" +
            f"FORGE_WOODPECKER_DB={db_dir / 'woodpecker.db'}\n",
            encoding="utf-8",
        )
        env = {
            "FORGE_ENV_FILE": str(env_file),
            "FORGE_STATE_DIR": str(state),
            "FORGE_BACKUP_RECEIPT": str(receipt_path),
            "FORGE_MOUNTINFO_FILE": str(mountinfo),
            "FORGE_VOLUME_MOUNT": str(scratch),
            "FORGE_VOLUME_MARKER": str(scratch / ".forge-volume"),
            "FORGE_NOW": now,
        }
        return env

    def test_status_red_without_recent_good_backup(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.fixture(base, None)
            result = run([str(script("forge-status"))], env=env)
            self.assertEqual(result.returncode, 1)
            self.assertIn("backup: RED", result.stdout)
            self.assertIn("no good backup receipt", result.stdout)

            env2 = self.fixture(base, {"status": "ok", "finished_at": "2026-12-21T00:00:00Z"})
            stale = run([str(script("forge-status"))], env=env2)
            self.assertEqual(stale.returncode, 1)
            self.assertIn("backup: RED", stale.stdout)
            self.assertIn("stale", stale.stdout)

            env3 = self.fixture(base, {"status": "failed", "finished_at": "2026-12-25T23:00:00Z"})
            failed = run([str(script("forge-status"))], env=env3)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("backup: RED", failed.stdout)

    def test_status_green_with_backup_inside_three_days(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.fixture(base, {"status": "ok", "finished_at": "2026-12-25T12:00:00Z"})
            result = run([str(script("forge-status"))], env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("backup: GREEN", result.stdout)
            self.assertIn("overall=GREEN", result.stdout)


    def test_status_is_green_on_agent_role_without_backup_receipt(self):
        with tmpdir() as td:
            base = Path(td)
            state = base / "run"
            state.mkdir()
            write_service_identity(state / "agent.pid", os.getpid(), "agent")
            env_file = base / "forge.env"
            env_file.write_text("FORGE_ROLE=agent\nFORGE_HOST=t480s\n", encoding="utf-8")
            env = {"FORGE_ENV_FILE": str(env_file), "FORGE_STATE_DIR": str(state), "FORGE_BACKUP_RECEIPT": str(base / "none.json")}
            result = run([str(script("forge-status"))], env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("agent: GREEN", result.stdout)
            self.assertNotIn("backup: RED", result.stdout)
            self.assertIn("overall=GREEN", result.stdout)

    def test_status_unverified_pid_is_not_believed_and_handles_permissions(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.fixture(base, {"status": "ok", "finished_at": "2026-12-25T12:00:00Z"})
            state = Path(env["FORGE_STATE_DIR"])
            # A pid file naming a live process that is not the recorded service is not believed.
            (state / "forgejo.pid").write_text("1\n", encoding="utf-8")
            (state / "forgejo.pid.identity.json").unlink(missing_ok=True)
            result = run([str(script("forge-status"))], env=env)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("forgejo: RED (stale or unverified pid file", result.stdout)
            self.assertIn("woodpecker: GREEN", result.stdout)
            self.assertIn("overall=RED", result.stdout)
            # Restore the valid identity, then make only the pid file unreadable.
            write_service_identity(state / "forgejo.pid", os.getpid(), "forgejo")
            ok = run([str(script("forge-status"))], env=env)
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("forgejo: GREEN", ok.stdout)
            self.assertIn("overall=GREEN", ok.stdout)
            if os.geteuid() != 0:
                os.chmod(state / "forgejo.pid", 0o000)
                try:
                    unreadable = run([str(script("forge-status"))], env=env)
                finally:
                    os.chmod(state / "forgejo.pid", 0o644)
                self.assertIn("forgejo: UNCHECKED", unreadable.stdout)
                self.assertIn("permission denied", unreadable.stdout)
                self.assertEqual(unreadable.returncode, 0, unreadable.stdout + unreadable.stderr)
                os.chmod(base / "data/forgejo.db", 0o000)
                partial = run([str(script("forge-status"))], env=env)
                self.assertIn("forgejo-db: UNCHECKED", partial.stdout)
                self.assertIn("permission denied", partial.stdout)
                self.assertEqual(partial.returncode, 0, partial.stdout + partial.stderr)
                os.chmod(base / "data/forgejo.db", 0o600)

    def test_status_without_root_handles_unstatable_database_directory_as_unchecked(self):
        if os.geteuid() == 0:
            self.skipTest("root can stat this fixture")
        with tmpdir() as td:
            base = Path(td)
            env = self.fixture(base, {"status": "ok", "finished_at": "2026-12-25T12:00:00Z"})
            data_dir = base / "data"
            os.chmod(data_dir, 0o000)
            try:
                result = run([str(script("forge-status"))], env=env)
            finally:
                os.chmod(data_dir, 0o755)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn("Traceback", output)
            self.assertIn("forgejo-db: UNCHECKED", result.stdout)
            self.assertIn("woodpecker-db: UNCHECKED", result.stdout)
            self.assertIn("permission denied", result.stdout)
            self.assertIn("overall=GREEN", result.stdout)


class SettingsTests(unittest.TestCase):
    def replace_env_values(self, path: Path, updates: dict) -> None:
        lines = []
        seen = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            key = line.split("=", 1)[0] if "=" in line and not line.startswith("#") else ""
            if key in updates:
                lines.append(f"{key}={updates[key]}")
                seen.add(key)
            else:
                lines.append(line)
        for key, value in updates.items():
            if key not in seen:
                lines.append(f"{key}={value}")
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_template_omits_settings_with_no_effect(self):
        template = (ROOT / "all/.local/share/dotcortex/forge/templates/forge.env").read_text(encoding="utf-8")
        keys = set(re.findall(r"^(FORGE_[A-Z0-9_]+)=", template, re.M))
        self.assertNotIn("FORGE_DATA_ROOT", keys)
        self.assertNotIn("FORGE_OPERATOR_HOME", keys)

    def test_ports_from_forge_env_reach_service_files_tailnet_status_and_reapply(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base / "server")
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            env_file = root / "etc/forge/forge.env"
            configured = {
                "FORGE_FORGEJO_PORT": "19110",
                "FORGE_WOODPECKER_PORT": "19111",
                "FORGE_GRPC_PORT": "19112",
                "FORGE_FORGEJO_TAILNET_PORT": "19220",
                "FORGE_WOODPECKER_TAILNET_PORT": "19221",
                "FORGE_GRPC_TAILNET_PORT": "19222",
            }
            self.replace_env_values(env_file, configured)
            reapplied = run(args + ["--apply"])
            self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
            self.assertNotIn("publish tailnet", reapplied.stdout)
            app_ini = (root / "etc/forgejo/app.ini").read_text(encoding="utf-8")
            self.assertIn("HTTP_PORT = 19110", app_ini)
            self.assertNotIn("HTTP_PORT = 8010", app_ini)
            server_env = (root / "etc/woodpecker/server.env").read_text(encoding="utf-8")
            self.assertIn("WOODPECKER_SERVER_ADDR=127.0.0.1:19111", server_env)
            self.assertIn("WOODPECKER_GRPC_ADDR=127.0.0.1:19112", server_env)
            state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
            self.assertNotIn("tailnet_mapping", state)
            self.assertNotIn("publish tailnet", reapplied.stdout)
            # The tailnet publish helper reads the same file.
            tailnet = run([str(script("forge-tailnet-publish")), "--print"], env={"FORGE_ENV_FILE": str(env_file)})
            self.assertEqual(tailnet.returncode, 0, tailnet.stdout + tailnet.stderr)
            self.assertIn("--https=19220 http://127.0.0.1:19110", tailnet.stdout)
            self.assertIn("--https=19221 http://127.0.0.1:19111", tailnet.stdout)
            self.assertIn("--https=19222 http://127.0.0.1:19112", tailnet.stdout)
            self.assertNotIn("--https=8220", tailnet.stdout)
            # Status reports the configured port mapping.
            status = run([str(script("forge-status"))], env={
                "FORGE_ENV_FILE": str(env_file),
                "FORGE_STATE_DIR": str(root / "run/forge"),
                "FORGE_BACKUP_RECEIPT": str(root / "var/lib/forge-setup/backup-last.json"),
                "FORGE_MOUNTINFO_FILE": str(root / "proc/self/mountinfo"),
            })
            port_lines = [line for line in status.stdout.splitlines() if line.startswith("ports:")]
            self.assertEqual(len(port_lines), 1, status.stdout + status.stderr)
            for value in configured.values():
                self.assertIn(value, port_lines[0])

            # Agent role: the agent dials the configured gRPC tailnet port and allowlist names it too.
            root2, home2 = RootSetupTests.make_root(RootSetupTests(), base / "agent")
            agent_args = RootSetupTests.base_args(RootSetupTests(), root2, home2, "t480s")
            self.assertEqual(run(agent_args + ["--apply"]).returncode, 0)
            agent_env_file = root2 / "etc/forge/forge.env"
            self.replace_env_values(agent_env_file, configured)
            agent_reapplied = run(agent_args + ["--apply"])
            self.assertEqual(agent_reapplied.returncode, 0, agent_reapplied.stdout + agent_reapplied.stderr)
            agent_env = (root2 / "etc/woodpecker/agent.env").read_text(encoding="utf-8")
            self.assertIn("WOODPECKER_SERVER=forge.test:19222", agent_env)
            self.assertNotIn("forge.test:8222", agent_env)
            allow = (root2 / "etc/forge/agent-allowlist.txt").read_text(encoding="utf-8")
            self.assertIn("forge.test 19222", allow)
            self.assertNotIn("forge.test 8222", allow)

    def test_every_setting_in_forge_env_template_is_used_by_a_program(self):
        template = (ROOT / "all/.local/share/dotcortex/forge/templates/forge.env").read_text(encoding="utf-8")
        keys = re.findall(r"^(FORGE_[A-Z0-9_]+)=", template, re.M)
        self.assertGreater(len(keys), 0)
        self.assertNotIn("FORGE_OPERATOR", keys)
        program_text = {}
        for path in sorted((ROOT / "all/.local/bin").glob("forge*")):
            if path.is_file():
                program_text[path.name] = path.read_text(encoding="utf-8")
        unused = [
            key for key in keys
            if not any(key_has_effect_in_source(text, key) for text in program_text.values())
        ]
        self.assertEqual(unused, [], f"template settings not read by any program: {unused}")
        # The strengthened check rejects comments, string text and reads whose result is never used.
        fake_template = (
            "FORGE_REAL_ONE=1\n"
            "FORGE_MENTIONED_IN_INLINE_COMMENT=2\n"
            "FORGE_MENTIONED_IN_STRING=3\n"
            "FORGE_READ_ONLY_NEVER_USED=4\n"
        )
        fake_keys = re.findall(r"^(FORGE_[A-Z0-9_]+)=", fake_template, re.M)
        fake_program = (
            'x = config.get("FORGE_REAL_ONE")\n'
            "print(x)\n"
            "y = 1  # FORGE_MENTIONED_IN_INLINE_COMMENT\n"
            'doc = "FORGE_MENTIONED_IN_STRING appears in this message"\n'
            'unused_read = config.get("FORGE_READ_ONLY_NEVER_USED")\n'
        )
        fake_unused = sorted(key for key in fake_keys if not key_has_effect_in_source(fake_program, key))
        self.assertEqual(
            fake_unused,
            ["FORGE_MENTIONED_IN_INLINE_COMMENT", "FORGE_MENTIONED_IN_STRING", "FORGE_READ_ONLY_NEVER_USED"],
        )

    def test_ports_refuse_duplicates_low_and_in_use_before_changes(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            env_file = root / "etc/forge/forge.env"
            original = env_file.read_text(encoding="utf-8")
            cases = []
            cases.append(({"FORGE_WOODPECKER_PORT": "8010"}, ("distinct", "FORGE_FORGEJO_PORT", "FORGE_WOODPECKER_PORT")))
            cases.append(({"FORGE_GRPC_PORT": "80"}, ("FORGE_GRPC_PORT", "1024")))
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            busy_port = listener.getsockname()[1]
            try:
                cases.append(({"FORGE_FORGEJO_PORT": str(busy_port)}, ("FORGE_FORGEJO_PORT", str(busy_port), "already in use")))
                for updates, phrases in cases:
                    env_file.write_text(original, encoding="utf-8")
                    self.replace_env_values(env_file, updates)
                    before = tree_snapshot(root)
                    refused = run(args + ["--apply"])
                    self.assertEqual(refused.returncode, 3, f"{updates}: {refused.stdout}{refused.stderr}")
                    for phrase in phrases:
                        self.assertIn(phrase, refused.stderr, f"{updates}: {refused.stderr}")
                    self.assertEqual(tree_snapshot(root), before, f"{updates} changed files before refusing")
            finally:
                listener.close()

    def test_setup_never_publishes_tailnet_and_helper_uses_current_ports(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            log = base / "tailscale.log"
            fake = base / "tailscale"
            fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"" + str(log) + "\"\n")
            fake.chmod(0o755)
            env = {"FORGE_TAILSCALE_BIN": str(fake)}
            applied = run(args + ["--apply"], env=env)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            self.assertNotIn("publish tailnet", applied.stdout)
            self.assertNotIn("withdraw tailnet", applied.stdout)
            def serve_calls():
                if not log.exists():
                    return []
                return [line for line in log.read_text(encoding="utf-8").splitlines() if "serve" in line]
            self.assertEqual(serve_calls(), [], "setup must never publish or withdraw a tailnet front")
            state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
            self.assertNotIn("tailnet_mapping", state)
            env_file = root / "etc/forge/forge.env"
            self.replace_env_values(env_file, {"FORGE_FORGEJO_PORT": "19110"})
            moved = run(args + ["--apply"], env=env)
            self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
            self.assertEqual(serve_calls(), [], "setup must never publish or withdraw a tailnet front")
            self.assertIn("HTTP_PORT = 19110", (root / "etc/forgejo/app.ini").read_text(encoding="utf-8"))
            helper = run([str(script("forge-tailnet-publish")), "--print"], env={"FORGE_ENV_FILE": str(env_file)})
            self.assertEqual(helper.returncode, 0, helper.stdout + helper.stderr)
            self.assertIn("--https=8220 http://127.0.0.1:19110", helper.stdout)
            self.assertNotIn("--https=8220 http://127.0.0.1:8010", helper.stdout)
            self.replace_env_values(env_file, {"FORGE_FORGEJO_TAILNET_PORT": "19220"})
            front = run(args + ["--apply"], env=env)
            self.assertEqual(front.returncode, 0, front.stdout + front.stderr)
            self.assertEqual(serve_calls(), [])
            helper2 = run([str(script("forge-tailnet-publish")), "--print"], env={"FORGE_ENV_FILE": str(env_file)})
            self.assertIn("--https=19220 http://127.0.0.1:19110", helper2.stdout)
            self.assertNotIn("--https=8220", helper2.stdout)

    def test_running_service_change_refuses_before_changes_and_prints_three_commands(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            fake_sup = make_fake_supervisor(base)
            env = fixture_ctl_env(root, fake_sup)
            env["FORGE_SUPERVISE_BIN"] = str(fake_sup)
            ctl = str(script("forge-ctl"))
            applied = run(args + ["--apply"], env=env)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            try:
                for role in ("forgejo", "woodpecker"):
                    started = run([ctl, "start", "--role", role], env=fixture_ctl_env(root, fake_sup))
                    self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                for port in (8010, 8011, 8012):
                    self.assertTrue(tcp_port_answers(port), port)
                env_file = root / "etc/forge/forge.env"
                self.replace_env_values(env_file, {
                    "FORGE_FORGEJO_PORT": "19110",
                    "FORGE_MEMORY_WOODPECKER_BYTES": "222222222",
                })
                before = tree_snapshot(root)
                dry = run(args + ["--dry-run"], env=env)
                self.assertEqual(dry.returncode, 3, dry.stdout + dry.stderr)
                self.assertIn("PLAN: change port FORGE_FORGEJO_PORT: 8010 -> 19110", dry.stdout)
                self.assertIn("PLAN: change memory limit FORGE_MEMORY_WOODPECKER_BYTES: 536870912 -> 222222222", dry.stdout)
                self.assertIn("running service forgejo", dry.stderr)
                self.assertIn("running service woodpecker", dry.stderr)
                self.assertEqual(tree_snapshot(root), before)
                refused = run(args + ["--apply"], env=env)
                self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
                self.assertEqual(tree_snapshot(root), before, "refusal must happen before any change")
                self.assertIn("running service forgejo", refused.stderr)
                self.assertIn("running service woodpecker", refused.stderr)
                command_lines = [line for line in refused.stderr.splitlines() if line.startswith("COMMAND: ")]
                stop_lines = [line for line in command_lines if "forge-ctl stop --role" in line]
                apply_lines = [line for line in command_lines if "forge-root-setup" in line and "--apply" in line]
                start_lines = [line for line in command_lines if "forge-ctl start --role" in line]
                self.assertTrue(stop_lines and apply_lines and start_lines, refused.stderr)
                stop_pos = max(refused.stderr.index(line) for line in stop_lines)
                apply_pos = min(refused.stderr.index(line) for line in apply_lines)
                start_pos = min(refused.stderr.index(line) for line in start_lines)
                self.assertLess(stop_pos, apply_pos)
                self.assertLess(apply_pos, start_pos)
                self.assertNotIn("ACTION:", refused.stdout)
                self.assertIn("HTTP_PORT = 8010", (root / "etc/forgejo/app.ini").read_text(encoding="utf-8"))
                state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                self.assertEqual(state["ports"]["forgejo"], 8010)
                self.assertEqual(state["memory_limits"]["woodpecker"], 536870912)
                self.assertTrue(tcp_port_answers(8010) and tcp_port_answers(8011))
                # Stop both by hand, then the same apply writes the files and touches no service.
                for role in ("woodpecker", "forgejo"):
                    stopped = run([ctl, "stop", "--role", role], env=fixture_ctl_env(root, fake_sup))
                    self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
                stopped_apply = run(args + ["--apply"], env=env)
                self.assertEqual(stopped_apply.returncode, 0, stopped_apply.stdout + stopped_apply.stderr)
                self.assertIn("PLAN: leave service forgejo stopped", stopped_apply.stdout)
                self.assertIn("PLAN: leave service woodpecker stopped", stopped_apply.stdout)
                self.assertNotIn("ACTION: stop service", stopped_apply.stdout)
                self.assertNotIn("ACTION: start service", stopped_apply.stdout)
                self.assertIn("HTTP_PORT = 19110", (root / "etc/forgejo/app.ini").read_text(encoding="utf-8"))
                self.assertFalse(tcp_port_answers(19110))
                state2 = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                self.assertEqual(state2["ports"]["forgejo"], 19110)
                self.assertEqual(state2["memory_limits"]["woodpecker"], 222222222)
                started = run([ctl, "start", "--role", "forgejo"], env=fixture_ctl_env(root, fake_sup))
                self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                self.assertTrue(tcp_port_answers(19110))
                self.assertFalse(tcp_port_answers(8010))
            finally:
                for role in ("forgejo", "woodpecker"):
                    run([ctl, "stop", "--role", role], env=fixture_ctl_env(root, fake_sup))
    def test_full_reapply_round_with_fake_listeners_for_both_roles(self):
        with tmpdir() as td:
            base = Path(td)
            ctl = str(script("forge-ctl"))
            for role, host in (("server", "kikin-kushi"), ("agent", "t480s")):
                root, home = RootSetupTests.make_root(RootSetupTests(), base / role)
                args = RootSetupTests.base_args(RootSetupTests(), root, home, host)
                fake_sup = make_fake_supervisor(base / role)
                env = fixture_ctl_env(root, fake_sup)
                env["FORGE_SUPERVISE_BIN"] = str(fake_sup)
                ctl_env = fixture_ctl_env(root, fake_sup)
                env_file = root / "etc/forge/forge.env"
                roles = ("forgejo", "woodpecker") if role == "server" else ("agent",)
                try:
                    self.assertEqual(run(args + ["--apply"], env=env).returncode, 0)
                    for item in roles:
                        started = run([ctl, "start", "--role", item], env=ctl_env)
                        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                    if role == "server":
                        for port in (8010, 8011, 8012):
                            self.assertTrue(tcp_port_answers(port), port)
                    else:
                        self.assertTrue((root / "run/forge/agent.pid").is_file())
                    dry = run(args + ["--dry-run"], env=env)
                    self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
                    self.assertIn("PLAN: no changes; wanted state matches the recorded last run", dry.stdout)
                    # Edit one port while running: refused, then stop/apply/start.
                    if role == "server":
                        self.replace_env_values(env_file, {"FORGE_FORGEJO_PORT": "19110"})
                        affected = ("forgejo",)
                    else:
                        self.replace_env_values(env_file, {"FORGE_GRPC_TAILNET_PORT": "19222"})
                        affected = ("agent",)
                    refused = run(args + ["--apply"], env=env)
                    self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
                    self.assertIn(f"running service {affected[0]}", refused.stderr)
                    for item in affected:
                        self.assertEqual(run([ctl, "stop", "--role", item], env=ctl_env).returncode, 0)
                    applied = run(args + ["--apply"], env=env)
                    self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
                    self.assertNotIn("ACTION: stop service", applied.stdout)
                    self.assertNotIn("ACTION: start service", applied.stdout)
                    for item in affected:
                        started = run([ctl, "start", "--role", item], env=ctl_env)
                        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                    if role == "server":
                        self.assertTrue(tcp_port_answers(19110))
                        self.assertFalse(tcp_port_answers(8010))
                    else:
                        self.assertIn("WOODPECKER_SERVER=forge.test:19222", (root / "etc/woodpecker/agent.env").read_text(encoding="utf-8"))
                    # Edit one limit while running: refused, then stop/apply/start.
                    if role == "server":
                        self.replace_env_values(env_file, {"FORGE_MEMORY_WOODPECKER_BYTES": "222222222"})
                        limit_role = "woodpecker"
                    else:
                        self.replace_env_values(env_file, {"FORGE_MEMORY_AGENT_BYTES": "400000000"})
                        limit_role = "agent"
                    refused_limit = run(args + ["--apply"], env=env)
                    self.assertEqual(refused_limit.returncode, 3, refused_limit.stdout + refused_limit.stderr)
                    self.assertIn(f"running service {limit_role}", refused_limit.stderr)
                    self.assertEqual(run([ctl, "stop", "--role", limit_role], env=ctl_env).returncode, 0)
                    one_limit = run(args + ["--apply"], env=env)
                    self.assertEqual(one_limit.returncode, 0, one_limit.stdout + one_limit.stderr)
                    self.assertEqual(run([ctl, "start", "--role", limit_role], env=ctl_env).returncode, 0)
                    state_limit = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                    if role == "server":
                        self.assertEqual(state_limit["memory_limits"]["woodpecker"], 222222222)
                    else:
                        self.assertEqual(state_limit["memory_limits"]["agent"], 400000000)
                    # Edit all six ports while running: refused; stop all, apply, start all.
                    updates = {
                        "FORGE_FORGEJO_PORT": "19210",
                        "FORGE_WOODPECKER_PORT": "19211",
                        "FORGE_GRPC_PORT": "19212",
                        "FORGE_FORGEJO_TAILNET_PORT": "19320",
                        "FORGE_WOODPECKER_TAILNET_PORT": "19321",
                        "FORGE_GRPC_TAILNET_PORT": "19322",
                    }
                    current = env_file.read_text(encoding="utf-8")
                    for key, value in updates.items():
                        lines = []
                        for line in current.splitlines():
                            if line.startswith(key + "="):
                                lines.append(f"{key}={value}")
                            else:
                                lines.append(line)
                        current = "\n".join(lines) + "\n"
                    env_file.write_text(current, encoding="utf-8")
                    refused_all = run(args + ["--apply"], env=env)
                    self.assertEqual(refused_all.returncode, 3, refused_all.stdout + refused_all.stderr)
                    for item in roles:
                        self.assertIn(f"running service {item}", refused_all.stderr)
                        self.assertEqual(run([ctl, "stop", "--role", item], env=ctl_env).returncode, 0)
                    all_six = run(args + ["--apply"], env=env)
                    self.assertEqual(all_six.returncode, 0, all_six.stdout + all_six.stderr)
                    state_all = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                    if role == "server":
                        self.assertEqual(state_all["ports"]["forgejo"], 19210)
                        self.assertEqual(state_all["ports"]["woodpecker"], 19211)
                        self.assertEqual(state_all["ports"]["grpc"], 19212)
                        for item in roles:
                            started = run([ctl, "start", "--role", item], env=ctl_env)
                            self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                        for port in (19210, 19211, 19212):
                            self.assertTrue(tcp_port_answers(port), port)
                    else:
                        self.assertEqual(state_all["ports"]["forgejo"], 19210)
                        self.assertEqual(state_all["ports"]["grpc_tailnet"], 19322)
                        self.assertIn("WOODPECKER_SERVER=forge.test:19322", (root / "etc/woodpecker/agent.env").read_text(encoding="utf-8"))
                        self.assertIn("forge.test 19322", (root / "etc/forge/agent-allowlist.txt").read_text(encoding="utf-8"))
                        self.assertEqual(run([ctl, "start", "--role", "agent"], env=ctl_env).returncode, 0)
                    # Undo refuses while services run and never stops them; after stopping it works.
                    if role == "server":
                        marker_before = (root / "srv/scratch/.forge-volume").read_text(encoding="utf-8")
                    refused_undo = run(args + ["--undo", "--apply"], env=env)
                    self.assertEqual(refused_undo.returncode, 3, refused_undo.stdout + refused_undo.stderr)
                    for item in roles:
                        self.assertIn(f"COMMAND: ", refused_undo.stderr)
                    if role == "server":
                        self.assertTrue(tcp_port_answers(19210))
                    for item in roles:
                        self.assertEqual(run([ctl, "stop", "--role", item], env=ctl_env).returncode, 0)
                    undone = run(args + ["--undo", "--apply"], env=env)
                    self.assertEqual(undone.returncode, 0, undone.stdout + undone.stderr)
                    self.assertTrue(env_file.is_file())
                    self.assertIn("FORGE_FORGEJO_PORT=19210", env_file.read_text(encoding="utf-8"))
                    self.assertIn("KEEP: file /etc/forge/forge.env was changed after installation; left in place and recorded as kept", undone.stdout)
                    self.assertFalse((root / "var/lib/forge-setup/state.json").exists())
                    for item in roles:
                        self.assertFalse((root / f"run/forge/{item}.pid").exists())
                    if role == "server":
                        self.assertEqual((root / "srv/scratch/.forge-volume").read_text(encoding="utf-8"), marker_before)
                        self.assertIn("kept together with FORGE_VOLUME_ID", undone.stdout)
                        for port in (19210, 19211, 19212):
                            self.assertFalse(tcp_port_answers(port), port)
                    # Apply again takes the kept file and volume identity over unchanged.
                    reapplied = run(args + ["--apply"], env=env)
                    self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
                    self.assertIn("FORGE_FORGEJO_PORT=19210", env_file.read_text(encoding="utf-8"))
                    state_again = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
                    self.assertEqual(state_again["ports"]["forgejo"], 19210)
                    if role == "server":
                        self.assertEqual((root / "srv/scratch/.forge-volume").read_text(encoding="utf-8"), marker_before)
                    settled = run(args + ["--dry-run"], env=env)
                    self.assertEqual(settled.returncode, 0, settled.stdout + settled.stderr)
                    self.assertIn("PLAN: no changes; wanted state matches the recorded last run", settled.stdout)
                finally:
                    for item in roles:
                        run([ctl, "stop", "--role", item], env=ctl_env)
    def test_undo_does_not_touch_tailnet_and_helper_withdraws_current_ports(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            env_file = root / "etc/forge/forge.env"
            self.replace_env_values(env_file, {
                "FORGE_FORGEJO_TAILNET_PORT": "19330",
                "FORGE_WOODPECKER_TAILNET_PORT": "19331",
                "FORGE_GRPC_TAILNET_PORT": "19332",
            })
            # Undo removes setup files only; it never runs tailscale.
            log = base / "tailscale.log"
            fake = base / "tailscale"
            fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"" + str(log) + "\"\n")
            fake.chmod(0o755)
            undone = run(args + ["--undo", "--apply"], env={"FORGE_TAILSCALE_BIN": str(fake)})
            self.assertEqual(undone.returncode, 0, undone.stdout + undone.stderr)
            self.assertFalse(log.exists())
            # The helper withdraws the fronts that stand in the current file.
            dry = run([str(script("forge-tailnet-publish")), "--undo", "--print"], env={"FORGE_ENV_FILE": str(env_file)})
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            for current in ("19330", "19331", "19332"):
                self.assertIn(f"--https={current} off", dry.stdout)
            for new in ("19331", "19332"):
                self.assertIn(f"--https={new} off", dry.stdout)

    def test_memory_limits_from_forge_env_reach_cgroup_and_service_environment(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            env_file = root / "etc/forge/forge.env"
            configured = {
                "FORGE_MEMORY_FORGEJO_BYTES": "111111111",
                "FORGE_MEMORY_WOODPECKER_BYTES": "222222222",
                "FORGE_MEMORY_AGENT_BYTES": "333333333",
            }
            self.replace_env_values(env_file, configured)
            # The shared reader parses all three limits.
            sys.path.insert(0, str(ROOT / "all/.local/bin"))
            import forge_common
            limits = forge_common.memory_limits(forge_common.load_env(env_file))
            self.assertEqual(limits, {"forgejo": 111111111, "woodpecker": 222222222, "agent": 333333333})
            # The setup reads them from the edited file and plans the cgroup limits with those values.
            dry = run(args)
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            self.assertIn("cgroup v2 memory limits: forgejo=111111111 woodpecker=222222222 agent=333333333", dry.stdout)
            # Each service environment carries its configured role limit.
            for role, expected in (("forgejo", 111111111), ("woodpecker", 222222222), ("agent", 333333333)):
                state_dir = base / f"state-{role}"
                state_dir.mkdir()
                secret_file = base / f"secret-{role}.env"
                secret_file.write_text("X=1\n", encoding="utf-8")
                sup_env = {
                    "FORGE_ENV_FILE": str(env_file),
                    "FORGE_STATE_DIR": str(state_dir),
                    "FORGE_START_GATE_DIR": str(base / f"gates-{role}"),
                    "FORGE_PERSISTENT_STATE_DIR": str(base / f"persist-{role}"),
                    "FORGE_SECRETS_FILE": str(secret_file),
                    "FORGE_ROLE_ENV_FILE": str(base / f"missing-role-env-{role}"),
                }
                code = (
                    "import importlib.machinery, importlib.util, json, sys\n"
                    "loader = importlib.machinery.SourceFileLoader('sv', sys.argv[1])\n"
                    "spec = importlib.util.spec_from_loader('sv', loader)\n"
                    "mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)\n"
                    "env = mod.Supervisor(sys.argv[2]).child_env()\n"
                    "print(env.get('FORGE_MEMORY_MAX_BYTES'))\n"
                )
                result = run([sys.executable, "-c", code, str(script("forge-supervise")), role], env=sup_env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.strip(), str(expected), role)

    def test_reapply_plan_compares_wanted_state_item_by_item_before_changes(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            first_dry = run(args + ["--dry-run"])
            self.assertEqual(first_dry.returncode, 0, first_dry.stdout + first_dry.stderr)
            self.assertIn("PLAN: set port FORGE_FORGEJO_PORT=8010", first_dry.stdout)
            self.assertIn("PLAN: set memory limit FORGE_MEMORY_AGENT_BYTES=1610612736", first_dry.stdout)
            self.assertIn("PLAN: install file /etc/forge/forge.env", first_dry.stdout)
            self.assertNotIn("publish tailnet", first_dry.stdout)
            self.assertNotIn("change tailnet front", first_dry.stdout)
            self.assertNotIn("withdraw tailnet front", first_dry.stdout)
            self.assertFalse((root / "var/lib/forge-setup/state.json").exists())
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            state = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["ports"]["forgejo"], 8010)
            self.assertEqual(state["memory_limits"]["woodpecker"], 536870912)
            self.assertNotIn("tailnet_mapping", state)
            second_dry = run(args + ["--dry-run"])
            self.assertEqual(second_dry.returncode, 0, second_dry.stdout + second_dry.stderr)
            self.assertIn("PLAN: no changes; wanted state matches the recorded last run", second_dry.stdout)
            env_file = root / "etc/forge/forge.env"
            self.replace_env_values(env_file, {
                "FORGE_FORGEJO_PORT": "19110",
                "FORGE_MEMORY_WOODPECKER_BYTES": "222222222",
            })
            before = tree_snapshot(root)
            planned = run(args + ["--dry-run"])
            self.assertEqual(planned.returncode, 0, planned.stdout + planned.stderr)
            self.assertIn("PLAN: change port FORGE_FORGEJO_PORT: 8010 -> 19110", planned.stdout)
            self.assertIn("PLAN: change memory limit FORGE_MEMORY_WOODPECKER_BYTES: 536870912 -> 222222222", planned.stdout)
            self.assertNotIn("publish tailnet", planned.stdout)
            self.assertNotIn("change tailnet front", planned.stdout)
            self.assertIn("PLAN: update file /etc/forgejo/app.ini", planned.stdout)
            self.assertEqual(tree_snapshot(root), before, "dry-run plan must change nothing")
            reapplied = run(args + ["--apply"])
            self.assertEqual(reapplied.returncode, 0, reapplied.stdout + reapplied.stderr)
            for expected in (
                "PLAN: change port FORGE_FORGEJO_PORT: 8010 -> 19110",
                "PLAN: change memory limit FORGE_MEMORY_WOODPECKER_BYTES: 536870912 -> 222222222",
                "PLAN: update file /etc/forgejo/app.ini",
            ):
                self.assertIn(expected, reapplied.stdout)
            state2 = json.loads((root / "var/lib/forge-setup/state.json").read_text(encoding="utf-8"))
            self.assertEqual(state2["ports"]["forgejo"], 19110)
            self.assertEqual(state2["memory_limits"]["woodpecker"], 222222222)
            self.assertNotIn("tailnet_mapping", state2)
            self.assertIn("HTTP_PORT = 19110", (root / "etc/forgejo/app.ini").read_text(encoding="utf-8"))
            settled = run(args + ["--dry-run"])
            self.assertEqual(settled.returncode, 0, settled.stdout + settled.stderr)
            self.assertIn("PLAN: no changes; wanted state matches the recorded last run", settled.stdout)

    def test_memory_limits_refuse_non_number_and_too_small_before_changes(self):
        cases = (
            ("FORGE_MEMORY_AGENT_BYTES", "not-a-number", ("must be an integer",)),
            ("FORGE_MEMORY_WOODPECKER_BYTES", "1024", ("minimum", "67108864", "64 MiB")),
            ("FORGE_MEMORY_AGENT_BYTES", "999999999999999999999999", ("maximum", "1 TiB")),
            ("FORGE_MEMORY_FORGEJO_BYTES", "0", ("minimum", "64 MiB")),
        )
        for key, bad_value, phrases in cases:
            with tmpdir() as td:
                base = Path(td)
                root, home = RootSetupTests.make_root(RootSetupTests(), base)
                args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
                applied = run(args + ["--apply"])
                self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
                env_file = root / "etc/forge/forge.env"
                self.replace_env_values(env_file, {key: bad_value})
                before = tree_snapshot(root)
                for extra in (["--dry-run"], ["--apply"]):
                    refused = run(args + extra)
                    self.assertEqual(refused.returncode, 3, f"{key}={bad_value}: {refused.stdout}{refused.stderr}")
                    self.assertIn(key, refused.stderr)
                    for phrase in phrases:
                        self.assertIn(phrase, refused.stderr)
                    self.assertEqual(tree_snapshot(root), before, f"{key}={bad_value} changed files before refusing")


    def write_proc_net(self, root: Path, entries: list[tuple[str, int, int, str]]) -> None:
        pnd = root / "proc/net"
        pnd.mkdir(parents=True, exist_ok=True)
        tables = {
            "tcp": ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"],
            "tcp6": ["  sl  local_address remote_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode"],
            "udp": ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode"],
        }
        for table, port, uid, state in entries:
            tables[table].append(
                f"   0: 0100007F:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000  {uid:10d}        0 12345 1"
            )
        for table, lines in tables.items():
            (pnd / table).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_port_in_use_check_refuses_every_listener_and_has_no_record_exception(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base / "server")
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            applied = run(args + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            passwd_lines = (root / "etc/passwd").read_text(encoding="utf-8").splitlines()
            uids = {}
            for line in passwd_lines:
                parts = line.split(":")
                if len(parts) > 3 and parts[0] in ("forgejo", "woodpecker"):
                    uids[parts[0]] = int(parts[2])
            env_file = root / "etc/forge/forge.env"
            original = env_file.read_text(encoding="utf-8")
            # A listener on a previously recorded port is somebody else because services are stopped,
            # even when the listener has the service user's uid.
            for uid in (0, 1234, uids["forgejo"], uids["woodpecker"]):
                self.write_proc_net(root, [("tcp", 8010, uid, "0A")])
                before = tree_snapshot(root)
                refused = run(args + ["--dry-run"])
                self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
                self.assertIn("FORGE_FORGEJO_PORT=8010", refused.stderr)
                self.assertIn("already in use by another process", refused.stderr)
                self.assertIn(f"uid {uid}", refused.stderr)
                self.assertEqual(tree_snapshot(root), before)
            # A listener on a public tailnet setting is also somebody else.
            self.write_proc_net(root, [("tcp", 8220, 0, "0A")])
            refused_front = run(args + ["--dry-run"])
            self.assertEqual(refused_front.returncode, 3, refused_front.stdout + refused_front.stderr)
            self.assertIn("FORGE_FORGEJO_TAILNET_PORT=8220", refused_front.stderr)
            # UDP sockets and non-role TCP ports are not listeners on the wanted TCP ports.
            self.write_proc_net(root, [("udp", 8010, 0, "07")])
            udp_ok = run(args + ["--dry-run"])
            self.assertEqual(udp_ok.returncode, 0, udp_ok.stdout + udp_ok.stderr)
            self.assertIn("PLAN: no changes; wanted state matches the recorded last run", udp_ok.stdout)
            # A verified running service on its unchanged port is genuinely the role's listener.
            self.write_proc_net(root, [])
            fake_sup = make_fake_supervisor(base / "server")
            ctl_env = fixture_ctl_env(root, fake_sup)
            ctl = str(script("forge-ctl"))
            try:
                for role in ("forgejo", "woodpecker"):
                    started = run([ctl, "start", "--role", role], env=ctl_env)
                    self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
                running_dry = run(args + ["--dry-run"])
                self.assertEqual(running_dry.returncode, 0, running_dry.stdout + running_dry.stderr)
                self.assertIn("PLAN: no changes; wanted state matches the recorded last run", running_dry.stdout)
                # A foreign listener on a new wanted port is refused while services run.
                self.replace_env_values(env_file, {"FORGE_FORGEJO_PORT": "19110"})
                self.write_proc_net(root, [("tcp", 19110, 0, "0A")])
                foreign_new = run(args + ["--dry-run"])
                self.assertEqual(foreign_new.returncode, 3, foreign_new.stdout + foreign_new.stderr)
                self.assertIn("FORGE_FORGEJO_PORT=19110", foreign_new.stderr)
                self.write_proc_net(root, [("tcp", 19110, uids["forgejo"], "0A")])
                own_new_still_foreign = run(args + ["--dry-run"])
                self.assertEqual(own_new_still_foreign.returncode, 3, own_new_still_foreign.stdout + own_new_still_foreign.stderr)
                self.assertIn("FORGE_FORGEJO_PORT=19110", own_new_still_foreign.stderr)
            finally:
                for role in ("forgejo", "woodpecker"):
                    run([ctl, "stop", "--role", role], env=ctl_env)
            # When stopped, even a service-uid listener on that port is somebody else.
            self.write_proc_net(root, [("tcp", 8010, uids["forgejo"], "0A")])
            env_file.write_text(original, encoding="utf-8")
            stopped_refuse = run(args + ["--dry-run"])
            self.assertEqual(stopped_refuse.returncode, 3, stopped_refuse.stdout + stopped_refuse.stderr)
            self.assertIn("FORGE_FORGEJO_PORT=8010", stopped_refuse.stderr)

            # The agent binds no listening ports, so local TCP/UDP listeners on those numbers do not refuse it.
            root2, home2 = RootSetupTests.make_root(RootSetupTests(), base / "agent")
            agent_args = RootSetupTests.base_args(RootSetupTests(), root2, home2, "t480s")
            self.assertEqual(run(agent_args + ["--apply"]).returncode, 0)
            self.write_proc_net(root2, [("tcp", 8010, 0, "0A"), ("tcp", 8011, 0, "0A"), ("udp", 8012, 0, "07")])
            agent_dry = run(agent_args + ["--dry-run"])
            self.assertEqual(agent_dry.returncode, 0, agent_dry.stdout + agent_dry.stderr)
            self.assertIn("PLAN: no changes; wanted state matches the recorded last run", agent_dry.stdout)

class NetworkSurfaceTests(unittest.TestCase):
    def test_chosen_ports_are_free_of_tracked_listeners(self):
        ours = {8010, 8011, 8012, 8220, 8221, 8222}
        tracked_kikin = {
            22, 25, 111, 139, 445, 631, 1716, 1995, 1996, 1997, 1999, 2049,
            3003, 3004, 3080, 4000, 4096, 5222, 5281, 5347, 6566, 7680, 7681,
            7682, 8073, 8098, 8384, 8642, 8741, 8765, 8799, 9090, 9091, 9119, 9222,
            3977, 3978, 3979, 4017, 4019,
        }
        self.assertFalse(ours & tracked_kikin)

    def test_forgejo_settings_lock_down_network_and_surface(self):
        ini = (ROOT / "all/.local/share/dotcortex/forge/templates/forgejo.app.ini").read_text(encoding="utf-8")
        self.assertIn("HTTP_ADDR = 127.0.0.1", ini)
        self.assertIn("HTTP_PORT = @FORGE_FORGEJO_PORT@", ini)
        self.assertIn("ROOT_URL = @FORGE_ORIGIN@/", ini)
        self.assertIn("DISABLE_REGISTRATION = true", ini)
        self.assertNotIn("ALLOW_ONLY_INTERNAL_REGISTRATION", ini)
        self.assertIn("REQUIRE_SIGNIN_VIEW = true", ini)
        self.assertIn("DISABLE_SSH = true", ini)
        self.assertIn("START_SSH_SERVER = false", ini)
        self.assertIn("FORCE_PRIVATE = true", ini)
        self.assertIn("OFFLINE_MODE = true", ini)
        self.assertIn("DISABLE_MIGRATIONS = true", ini)
        self.assertNotIn("DISABLE_MIRRORS", ini)
        self.assertIn("DB_TYPE = sqlite3\nPATH = /srv/scratch/forge/forgejo/data/forgejo.db\n", ini)
        for section in ("mailer", "actions", "cron", "update_checker", "mirror", "metrics", "telemetry", "federation"):
            match = re.search(rf"\[{section}\](.*?)(?=\n\[|\Z)", ini, re.S)
            self.assertIsNotNone(match, section)
            self.assertIn("ENABLED = false", match.group(1), section)
        self.assertIn("[cron.update_checker]\nENABLED = false\nRUN_AT_START = false", ini)

    def test_woodpecker_server_and_agent_settings(self):
        server = (ROOT / "all/.local/share/dotcortex/forge/templates/woodpecker-server.env").read_text(encoding="utf-8")
        self.assertIn("WOODPECKER_OPEN=false", server)
        self.assertIn("WOODPECKER_SERVER_ADDR=127.0.0.1:@FORGE_WOODPECKER_PORT@", server)
        self.assertIn("WOODPECKER_GRPC_ADDR=127.0.0.1:@FORGE_GRPC_PORT@", server)
        self.assertIn("WOODPECKER_DISABLE_VERSION_CHECK=true", server)
        self.assertIn("WOODPECKER_TELEMETRY=false", server)
        self.assertIn("WOODPECKER_FORGEJO=true", server)
        self.assertIn("WOODPECKER_FORGEJO_URL=@FORGE_ORIGIN@", server)
        self.assertIn("WOODPECKER_DATABASE_DATASOURCE=/srv/scratch/forge/woodpecker/woodpecker.db", server)
        self.assertNotIn("SMTP", server.upper())
        self.assertNotIn("HOME", server)
        agent = (ROOT / "all/.local/share/dotcortex/forge/templates/woodpecker-agent.env").read_text(encoding="utf-8")
        self.assertIn("WOODPECKER_SERVER=@GRPC_HOST@:@FORGE_GRPC_TAILNET_PORT@", agent)
        self.assertIn("WOODPECKER_BACKEND=local", agent)
        self.assertIn("WOODPECKER_MAX_WORKFLOWS=1", agent)
        self.assertIn("WOODPECKER_GRPC_SECURE=true", agent)
        self.assertIn("WOODPECKER_GRPC_SKIP_VERIFY=false", agent)
        self.assertIn("WOODPECKER_BACKEND_LOCAL_TEMP_DIR=/var/lib/forge-agent/workspace", agent)
        self.assertNotIn("/home", agent)
        self.assertNotIn("FORGEJO_SECRET", agent)

    def test_tailnet_publish_prints_applies_and_undoes_loopback_fronts(self):
        result = run([str(script("forge-tailnet-publish")), "--print"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("tailscale serve --bg --https=8220 http://127.0.0.1:8010", result.stdout)
        self.assertIn("tailscale serve --bg --https=8221 http://127.0.0.1:8011", result.stdout)
        self.assertIn("tailscale serve --bg --https=8222 http://127.0.0.1:8012", result.stdout)
        with tmpdir() as td:
            base = Path(td)
            log = base / "tailscale.log"
            fake = base / "tailscale"
            fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$FAKE_LOG\"\n")
            fake.chmod(0o755)
            env_file = base / "forge.env"
            record = base / "tailnet.json"
            env = {
                "FORGE_ENV_FILE": str(env_file),
                "FORGE_TAILSCALE_BIN": str(fake),
                "FAKE_LOG": str(log),
                "FORGE_TAILNET_RECORD": str(record),
            }
            listeners = {}
            def listen(port: int):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                sock.listen(1)
                listeners[port] = sock
            def write_env(local: int, public: int):
                env_file.write_text(
                    "FORGE_ROLE=server\n"
                    f"FORGE_FORGEJO_PORT={local}\nFORGE_WOODPECKER_PORT={local + 1}\nFORGE_GRPC_PORT={local + 2}\n"
                    f"FORGE_FORGEJO_TAILNET_PORT={public}\nFORGE_WOODPECKER_TAILNET_PORT={public + 1}\nFORGE_GRPC_TAILNET_PORT={public + 2}\n",
                    encoding="utf-8",
                )
            try:
                local_base = 29100
                public_base = 29200
                write_env(local_base, public_base)
                # Silent targets are refused before any tailscale command runs.
                silent = run([str(script("forge-tailnet-publish")), "--apply"], env=env)
                self.assertEqual(silent.returncode, 3, silent.stdout + silent.stderr)
                self.assertIn("not answering", silent.stderr)
                self.assertFalse(log.exists(), "must not publish a front to a silent port")
                for offset in (0, 1, 2):
                    listen(local_base + offset)
                applied = run([str(script("forge-tailnet-publish")), "--apply"], env=env)
                self.assertEqual(applied.returncode, 0, applied.stderr)
                calls = log.read_text(encoding="utf-8").splitlines()
                self.assertTrue(any(f"--https={public_base} http://127.0.0.1:{local_base}" in call for call in calls))
                self.assertTrue(any(f"--https={public_base + 2} http://127.0.0.1:{local_base + 2}" in call for call in calls))
                # Moving the target port withdraws the old front before pointing to the new port.
                for offset in (0, 1, 2):
                    listeners.pop(local_base + offset).close()
                for offset in (0, 1, 2):
                    listen(local_base + 10 + offset)
                write_env(local_base + 10, public_base)
                moved = run([str(script("forge-tailnet-publish")), "--apply"], env=env)
                self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
                lines = log.read_text(encoding="utf-8").splitlines()
                off_index = lines.index(f"serve --https={public_base} off")
                new_index = lines.index(f"serve --bg --https={public_base} http://127.0.0.1:{local_base + 10}")
                self.assertLess(off_index, new_index)
                undone = run([str(script("forge-tailnet-publish")), "--undo"], env=env)
                self.assertEqual(undone.returncode, 0, undone.stderr)
                calls = log.read_text(encoding="utf-8").splitlines()
                self.assertTrue(any(f"--https={public_base + 1} off" in call for call in calls))
            finally:
                for sock in listeners.values():
                    sock.close()

    def test_root_setup_renders_network_templates_per_role(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            server = run(RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi") + ["--apply"])
            self.assertEqual(server.returncode, 0, server.stderr + server.stdout)
            app_ini = (root / "etc/forgejo/app.ini").read_text(encoding="utf-8")
            self.assertIn("ROOT_URL = https://forge.test/", app_ini)
            self.assertIn("DOMAIN = forge.test", app_ini)
            self.assertEqual((root / "etc/forgejo/app.ini").stat().st_mode & 0o777, 0o640)
            server_env = (root / "etc/woodpecker/server.env").read_text(encoding="utf-8")
            self.assertIn("WOODPECKER_HOST=https://ci.test", server_env)
            self.assertIn("WOODPECKER_ADMIN=admin-test", server_env)
            self.assertFalse((root / "etc/woodpecker/agent.env").exists())
            self.assertTrue((root / "usr/local/lib/forge-setup/bin/forge-tailnet-publish").is_file())
            self.assertFalse((root / "etc/forge/agent-allowlist.txt").exists())

            root2, home2 = RootSetupTests.make_root(RootSetupTests(), base / "agent")
            agent = run(RootSetupTests.base_args(RootSetupTests(), root2, home2, "t480s") + ["--apply"])
            self.assertEqual(agent.returncode, 0, agent.stderr + agent.stdout)
            agent_env = (root2 / "etc/woodpecker/agent.env").read_text(encoding="utf-8")
            self.assertIn("WOODPECKER_SERVER=forge.test:8222", agent_env)
            self.assertFalse((root2 / "etc/forgejo/app.ini").exists())
            self.assertFalse((root2 / "etc/woodpecker/server.env").exists())


class SupervisionTests(unittest.TestCase):
    def make_supervisor_fixture(self, base: Path):
        scratch = base / "scratch"
        scratch.mkdir()
        (scratch / ".forge-volume").write_text("forge-scratch-v1\n", encoding="utf-8")
        mountinfo = base / "mountinfo"
        mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
        db_dir = base / "db"
        db_dir.mkdir()
        good_db = db_dir / "forgejo.db"
        for db_file in (good_db, db_dir / "woodpecker.db"):
            conn = sqlite3.connect(db_file)
            conn.execute("CREATE TABLE t (id INTEGER)")
            conn.commit()
            conn.close()
        env = {
            "FORGE_ROLE": "server",
            "FORGE_HOST": "kikin-kushi",
            "FORGE_STATE_DIR": str(base / "run"),
            "FORGE_SCRATCH_MOUNT": str(scratch),
            "FORGE_SCRATCH_MARKER": str(scratch / ".forge-volume"),
            "FORGE_MOUNTINFO_FILE": str(mountinfo),
            "FORGE_FORGEJO_DB": str(good_db),
            "FORGE_WOODPECKER_DB": str(db_dir / "woodpecker.db"),
            "FORGE_ALERT_SPOOL": str(base / "spool"),
            "FORGE_ALERT_AUDIENCE": "operator-test",
            "FORGE_SECRETS_DIR": str(base / "secrets"),
            "FORGE_STOP_WAIT_SECONDS": "0.3",
            "FORGE_PERSISTENT_STATE_DIR": str(base / "persist"),
            "FORGE_PROC_ROOT": str(base / "proc-empty"),
            "FORGE_PLAY_SETTINGS": str(base / "play.conf"),
            "FORGE_PLAY_STATE": str(base / "play-state.json"),
            "FORGE_CGROUP_BASE": str(base / "cgroup/forge"),
        }
        (base / "proc-empty").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            ROOT / "all/.local/share/dotcortex/forge/templates/play.conf",
            base / "play.conf",
        )
        return env, scratch, mountinfo, db_dir

    def test_supervisor_stops_on_volume_loss_alerts_once_and_checks_db_before_restart(self):
        with tmpdir() as td:
            base = Path(td)
            env, scratch, mountinfo, db_dir = self.make_supervisor_fixture(base)
            child = base / "fake-service"
            marker = base / "child-env.txt"
            child.write_text("#!/bin/sh\nprintf 'GOMEMLIMIT=%s\\nFOLDER=%s\\n' \"$GOMEMLIMIT\" \"$(pwd -P)\" > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env.update({"FORGE_SERVICE_BINARY": str(child), "FORGE_AGENT_NO_SANDBOX": "1"})
            # Simulate a running service under the supervisor before the volume disappears.
            run_dir = base / "run"
            run_dir.mkdir()
            sleeper = subprocess.Popen(["sleep", "30"])
            (run_dir / "forgejo.pid").write_text(str(sleeper.pid), encoding="utf-8")
            try:
                mountinfo.write_text("1 0 8:1 / / rw - ext4 /dev/sda1 rw\n", encoding="utf-8")
                lost = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
                self.assertEqual(lost.returncode, 3, lost.stderr + lost.stdout)
                self.assertFalse((run_dir / "forgejo.pid").exists())
                time.sleep(0.2)
                self.assertIsNone(sleeper.poll(), "supervisor must not signal a pid it did not record")
                try:
                    sleeper.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    sleeper.kill()
                    sleeper.wait()
                spool = base / "spool"
                alerts = list(spool.glob("*.json"))
                self.assertEqual(len(alerts), 1, alerts)
                event = json.loads(alerts[0].read_text(encoding="utf-8"))
                self.assertEqual(event["kind"], "volume_lost")
                self.assertEqual(event["schema"], "helmcortex.notification.v1")
                self.assertIn("stopped", event["title"])
                again = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
                self.assertEqual(again.returncode, 3)
                self.assertEqual(len(list(spool.glob("*.json"))), 1)

                # Volume returns but the database is corrupt: must check and refuse before start.
                mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
                corrupt = db_dir / "forgejo.db"
                corrupt.write_bytes(b"corrupt db" * 100)
                bad = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
                self.assertEqual(bad.returncode, 5, bad.stderr + bad.stdout)
                self.assertFalse((run_dir / "forgejo.pid").exists())
                self.assertTrue(any(json.loads(p.read_text(encoding="utf-8"))["kind"] == "db_corrupt" for p in spool.glob("*.json")))

                # Fix the database: start happens and GOMEMLIMIT is set.
                corrupt.unlink()
                conn = sqlite3.connect(corrupt)
                conn.execute("CREATE TABLE t (id INTEGER)")
                conn.commit()
                conn.close()
                started = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
                self.assertEqual(started.returncode, 0, started.stderr + started.stdout)
                pid = int((run_dir / "forgejo.pid").read_text(encoding="utf-8"))
                try:
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and not marker.exists():
                        time.sleep(0.05)
                    self.assertTrue(marker.exists())
                    self.assertIn("GOMEMLIMIT=768MiB", marker.read_text(encoding="utf-8"))
                    self.assertIn("FOLDER=/\n", marker.read_text(encoding="utf-8"), "the service must not inherit the caller's folder")
                    for name in ("secret_key", "internal_token", "oauth2_jwt_secret", "lfs_jwt_secret"):
                        secret_file = base / "secrets" / name
                        self.assertTrue(secret_file.is_file(), name)
                        self.assertEqual(secret_file.stat().st_mode & 0o777, 0o600)
                        self.assertNotIn(secret_file.read_text(encoding="utf-8"), marker.read_text(encoding="utf-8"))
                finally:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline and pid_alive_pid(pid):
                        time.sleep(0.05)
                    if pid_alive_pid(pid):
                        os.kill(pid, signal.SIGKILL)
            finally:
                if sleeper.poll() is None:
                    sleeper.kill()
                    sleeper.wait()

    def test_service_starts_only_with_complete_secrets(self):
        cases = {
            "forgejo": ("secret_key", "internal_token", "oauth2_jwt_secret", "lfs_jwt_secret"),
            "woodpecker": ("woodpecker.env",),
        }
        for role, names in cases.items():
            for damage in ("symlink", "cut off", "empty"):
                with self.subTest(role=role, damage=damage), tmpdir() as td:
                    base = Path(td)
                    env, *_ = self.make_supervisor_fixture(base)
                    marker = base / "child-started"
                    child = base / "fake-service"
                    child.write_text("#!/bin/sh\necho \"${WOODPECKER_AGENT_SECRET:-none}\" > '" + str(marker) + "'\nexec sleep 30\n")
                    child.chmod(0o755)
                    env.update({"FORGE_SERVICE_BINARY": str(child), "FORGE_AGENT_NO_SANDBOX": "1", "FORGE_ROLE_ENV_FILE": str(base / "none.env")})
                    folder = base / "secrets"
                    folder.mkdir(mode=0o700)
                    for name in names:
                        if damage == "symlink":
                            (base / name).write_text("elsewhere\n", encoding="utf-8")
                            (folder / name).symlink_to(base / name)
                        else:
                            (folder / name).write_text("" if damage == "empty" else "abc", encoding="utf-8")
                    result = run([str(script("forge-supervise")), "--role", role, "--once"], env=env)
                    pid_file = base / "run" / f"{role}.pid"
                    if damage != "empty":
                        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
                        self.assertIn("REFUSED", result.stderr)
                        self.assertFalse(pid_file.exists())
                        self.assertFalse(marker.exists(), "the service must not start on a bad secret")
                        continue
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    try:
                        deadline = time.monotonic() + 3
                        while time.monotonic() < deadline and not (marker.exists() and marker.read_text(encoding="utf-8")):
                            time.sleep(0.05)
                        self.assertTrue(all((folder / name).stat().st_size for name in names))
                        self.assertRegex(marker.read_text(encoding="utf-8"), r"\A[0-9a-f]{64}\n\Z" if role == "woodpecker" else r"\Anone\n\Z")
                    finally:
                        os.killpg(int(pid_file.read_text(encoding="utf-8")), signal.SIGKILL)

    def test_server_refuses_missing_or_empty_database_after_it_was_set_up(self):
        with tmpdir() as td:
            base = Path(td)
            env, _scratch, _mountinfo, db_dir = self.make_supervisor_fixture(base)
            child = base / "fake-service"
            marker = base / "child-started"
            child.write_text("#!/bin/sh\necho started > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env.update({"FORGE_SERVICE_BINARY": str(child), "FORGE_AGENT_NO_SANDBOX": "1"})
            run_dir = base / "run"
            first = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
            pid = int((run_dir / "forgejo.pid").read_text(encoding="utf-8"))
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and pid_alive_pid(pid):
                time.sleep(0.05)
            state = json.loads((run_dir / "forgejo.state.json").read_text(encoding="utf-8"))
            self.assertTrue(state.get("started_before"))
            (run_dir / "forgejo.pid").unlink(missing_ok=True)
            marker.unlink(missing_ok=True)
            (db_dir / "woodpecker.db").unlink()
            missing = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(missing.returncode, 5, missing.stderr + missing.stdout)
            self.assertFalse(marker.exists(), "service must not start after its database disappeared")
            self.assertFalse((run_dir / "forgejo.pid").exists())
            zero = db_dir / "woodpecker.db"
            zero.write_bytes(b"")
            empty = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(empty.returncode, 5, empty.stderr + empty.stdout)
            self.assertFalse(marker.exists(), "service must not start on an empty database")

    def test_started_before_survives_reboot_and_missing_or_empty_db_stops_start_and_turns_status_red(self):
        with tmpdir() as td:
            base = Path(td)
            env, scratch, mountinfo, db_dir = self.make_supervisor_fixture(base)
            marker = base / "child-started"
            child = base / "fake-service"
            child.write_text("#!/bin/sh\necho started > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env.update({"FORGE_SERVICE_BINARY": str(child), "FORGE_AGENT_NO_SANDBOX": "1"})
            run_dir = base / "run"
            # Fresh machine: missing databases are allowed on the first start.
            (db_dir / "forgejo.db").unlink()
            (db_dir / "woodpecker.db").unlink()
            first = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            pid = int((run_dir / "forgejo.pid").read_text(encoding="utf-8"))
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not marker.exists():
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
            finally:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and pid_alive_pid(pid):
                    time.sleep(0.05)
            persistent = base / "persist/supervise-forgejo.json"
            self.assertTrue(persistent.is_file(), "started_before was not written to disk outside /run")
            self.assertTrue(json.loads(persistent.read_text(encoding="utf-8")).get("started_before"))
            # Reboot: /run is wiped, only disk state remains. Missing database refuses start.
            shutil.rmtree(run_dir)
            marker.unlink(missing_ok=True)
            missing = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(missing.returncode, 5, missing.stdout + missing.stderr)
            self.assertIn("missing database", missing.stderr)
            self.assertFalse(marker.exists())
            self.assertFalse((run_dir / "forgejo.pid").exists())
            # status turns red with one clear sentence for the missing database.
            receipt = base / "receipt.json"
            receipt.write_text(json.dumps({"status": "ok", "finished_at": "2026-12-26T00:00:00Z"}), encoding="utf-8")
            env_file = base / "forge.env"
            env_file.write_text("FORGE_ROLE=server\n", encoding="utf-8")
            status_env = {
                "FORGE_ENV_FILE": str(env_file),
                "FORGE_STATE_DIR": str(run_dir),
                "FORGE_SCRATCH_MOUNT": str(scratch),
                "FORGE_SCRATCH_MARKER": str(scratch / ".forge-volume"),
                "FORGE_MOUNTINFO_FILE": str(mountinfo),
                "FORGE_FORGEJO_DB": str(db_dir / "forgejo.db"),
                "FORGE_WOODPECKER_DB": str(db_dir / "woodpecker.db"),
                "FORGE_BACKUP_RECEIPT": str(receipt),
                "FORGE_NOW": "2026-12-26T01:00:00Z",
            }
            status_missing = run([str(script("forge-status"))], env=status_env)
            self.assertEqual(status_missing.returncode, 1, status_missing.stdout + status_missing.stderr)
            self.assertIn("forgejo-db: RED (missing database", status_missing.stdout)
            self.assertIn("overall=RED", status_missing.stdout)
            # A zero-byte database is also refused after a reboot and shown red.
            zero = db_dir / "woodpecker.db"
            zero.write_bytes(b"")
            empty = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(empty.returncode, 5, empty.stdout + empty.stderr)
            self.assertIn("empty database", empty.stderr)
            self.assertFalse(marker.exists())
            status_empty = run([str(script("forge-status"))], env=status_env)
            self.assertEqual(status_empty.returncode, 1, status_empty.stdout + status_empty.stderr)
            self.assertIn("woodpecker-db: RED (empty database", status_empty.stdout)
            self.assertIn("overall=RED", status_empty.stdout)
            # Repairing both databases lets the same persistent state start normally again.
            for db in (db_dir / "forgejo.db", db_dir / "woodpecker.db"):
                db.unlink(missing_ok=True)
                conn = sqlite3.connect(db)
                conn.execute("CREATE TABLE t (id INTEGER)")
                conn.commit()
                conn.close()
            started = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
            pid2 = int((run_dir / "forgejo.pid").read_text(encoding="utf-8"))
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not marker.exists():
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
            finally:
                try:
                    os.killpg(pid2, signal.SIGKILL)
                except OSError:
                    pass

    def test_agent_does_not_start_without_egress_rules_and_loads_them_first(self):
        with tmpdir() as td:
            base = Path(td)
            env, _scratch, _mountinfo, _db = self.make_supervisor_fixture(base)
            allow = base / "allowlist.txt"
            allow.write_text("forge.test 8222\n", encoding="utf-8")
            resolve = base / "resolve.txt"
            resolve.write_text("forge.test 203.0.113.10\n", encoding="utf-8")
            dns = base / "resolv.conf"
            dns.write_text("nameserver 203.0.113.53\n", encoding="utf-8")
            nft_log = base / "nft.log"
            nft_ok = base / "nft.ok"
            nft = base / "fake-nft"
            nft.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "with open(os.environ['FAKE_NFT_LOG'], 'a') as handle: handle.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "if os.environ.get('FAKE_NFT_FAIL') == '1': sys.exit(9)\n"
                "if sys.argv[1:2] == ['-f']: open(os.environ['FAKE_NFT_OK'], 'w').write('ok')\n"
                "sys.exit(0)\n"
            )
            nft.chmod(0o755)
            marker = base / "child-ran"
            child = base / "fake-agent"
            child.write_text(
                "#!/bin/sh\n"
                "if grep -q '^list table inet forge_agent' '" + str(nft_log) + "' 2>/dev/null; then echo nft-first > '" + str(marker) + "'; fi\n"
                "exec sleep 30\n"
            )
            child.chmod(0o755)
            env.update({
                "FORGE_ROLE": "agent",
                "FORGE_HOST": "t480s",
                "FORGE_AGENT_UID": "390",
                "FORGE_AGENT_ALLOWLIST": str(allow),
                "FORGE_AGENT_NET_RESOLVE_FILE": str(resolve),
                "FORGE_AGENT_DNS_FILE": str(dns),
                "FORGE_NFT_BIN": str(nft),
                "FAKE_NFT_LOG": str(nft_log),
                "FAKE_NFT_OK": str(nft_ok),
                "FORGE_SERVICE_BINARY": str(child),
                "FORGE_AGENT_NO_SANDBOX": "1",
                "FORGE_STATE_DIR": str(base / "agent-run"),
            })
            failed_env = dict(env, FAKE_NFT_FAIL="1")
            failed = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=failed_env)
            self.assertEqual(failed.returncode, 8, failed.stderr + failed.stdout)
            self.assertFalse(marker.exists(), "agent child must not start when egress rules fail")
            self.assertFalse((base / "agent-run/agent.pid").exists())
            alerts = list((base / "spool").glob("*.json"))
            self.assertTrue(any(json.loads(p.read_text(encoding="utf-8"))["kind"] == "agent_net_failed" for p in alerts))

            started = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
            self.assertEqual(started.returncode, 0, started.stderr + started.stdout)
            pid = int((base / "agent-run/agent.pid").read_text(encoding="utf-8"))
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and not marker.exists():
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), "egress rules must be loaded before the child starts")
                self.assertEqual(marker.read_text(encoding="utf-8").strip(), "nft-first")
                calls = nft_log.read_text(encoding="utf-8").splitlines()
                self.assertTrue(any(call.startswith("delete table inet forge_agent") for call in calls))
                self.assertTrue(any(call.startswith("-f ") for call in calls))
                self.assertTrue(any(call.startswith("list table inet forge_agent") for call in calls))
            finally:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except OSError:
                    pass
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and pid_alive_pid(pid):
                    time.sleep(0.05)
                if pid_alive_pid(pid):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except OSError:
                        pass

    def test_start_gates_stop_cron_until_operator_removes_them(self):
        with tmpdir() as td:
            base = Path(td)
            env, _scratch, _mountinfo, _db = self.make_supervisor_fixture(base)
            marker = base / "child-started"
            child = base / "fake-service"
            child.write_text("#!/bin/sh\necho started > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env.update({
                "FORGE_SERVICE_BINARY": str(child),
                "FORGE_AGENT_NO_SANDBOX": "1",
                "FORGE_START_GATE_DIR": str(base / "gate"),
            })
            gate_dir = base / "gate"
            gate_dir.mkdir()
            # Persistent hold gate: cron invocation does nothing even with no runtime stop flag.
            (gate_dir / "hold-forgejo").write_text("held\n", encoding="utf-8")
            held = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(held.returncode, 0, held.stderr + held.stdout)
            self.assertFalse(marker.exists())
            self.assertFalse((base / "run/forgejo.pid").exists())
            # Runtime stop gate also holds the role.
            (gate_dir / "hold-forgejo").unlink()
            run_dir = base / "run"
            run_dir.mkdir(exist_ok=True)
            (run_dir / "forgejo.stop").write_text("held\n", encoding="utf-8")
            still_held = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(still_held.returncode, 0, still_held.stderr + still_held.stdout)
            self.assertFalse(marker.exists())
            # Operator hand start removes the gate; the next run starts the service.
            (run_dir / "forgejo.stop").unlink()
            started = run([str(script("forge-supervise")), "--role", "forgejo", "--once"], env=env)
            self.assertEqual(started.returncode, 0, started.stderr + started.stdout)
            pid = int((run_dir / "forgejo.pid").read_text(encoding="utf-8"))
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not marker.exists():
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
            finally:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass

    def test_agent_supervisor_stops_itself_on_battery(self):
        with tmpdir() as td:
            base = Path(td)
            env, _scratch, _mountinfo, _db = self.make_supervisor_fixture(base)
            bat = base / "power_supply"
            (bat / "BAT0").mkdir(parents=True)
            (bat / "BAT0" / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "AC").mkdir()
            (bat / "AC" / "type").write_text("Mains\n", encoding="utf-8")
            (bat / "AC" / "online").write_text("0\n", encoding="utf-8")
            env.update({
                "FORGE_ROLE": "agent",
                "FORGE_BATTERY_ROOT": str(bat),
                "FORGE_STATE_DIR": str(base / "agent-run"),
            })
            # forge-battery-check is added in the next commit; if absent, simulate directly later.
            if not (ROOT / "all/.local/bin/forge-battery-check").exists():
                self.skipTest("battery helper not present yet")
            result = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
            self.assertEqual(result.returncode, 4, result.stderr + result.stdout)
            self.assertFalse((base / "agent-run" / "agent.pid").exists())
            self.assertEqual(json.loads((base / "agent-run" / "agent.state.json").read_text(encoding="utf-8"))["battery"], "discharging")

    def test_ctl_start_requires_alive_service_answering_port_and_reports_log(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base / "root")
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            fake_sup = make_fake_supervisor(base / "root")
            ctl_env = fixture_ctl_env(root, fake_sup)
            ctl_env["FORGE_START_WAIT_SECONDS"] = "0.6"
            ctl_env["FORGE_BACKUP_CLIENT_ADDRESS"] = "203.0.113.5"
            ctl = str(script("forge-ctl"))
            self.assertEqual(run(args + ["--apply"], env=ctl_env).returncode, 0)
            log_path = root / "var/log/forge/forgejo.log"
            # Port never answers (supervisor dies before binding).
            failing_env = dict(ctl_env, FAKE_FAIL_PORT="8010")
            failed = run([ctl, "start", "--role", "forgejo"], env=failing_env)
            self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
            self.assertIn("did not stay running", failed.stderr)
            self.assertIn(str(log_path), failed.stderr)
            self.assertIn("log", failed.stderr)
            # Process is alive and recorded but the port stays silent: still an error with the log path.
            silent = base / "silent-supervise"
            silent.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys, time\n"
                "from pathlib import Path\n"
                "role = sys.argv[sys.argv.index('--role') + 1]\n"
                "root = Path(os.environ['FORGE_ENV_FILE']).resolve().parents[2]\n"
                "state = Path(os.environ['FORGE_STATE_DIR']); state.mkdir(parents=True, exist_ok=True)\n"
                "sys.path.insert(0, str(root / 'usr/local/lib/forge-setup/bin'))\n"
                "from forge_common import write_process_record\n"
                "write_process_record(state / (role + '.pid'), os.getpid(), role, 'service', expected_uid=os.geteuid())\n"
                "write_process_record(state / (role + '.supervisor.pid'), os.getpid(), role, 'supervisor', expected_uid=os.geteuid())\n"
                "time.sleep(60)\n"
            )
            silent.chmod(0o755)
            silent_env = fixture_ctl_env(root, silent)
            silent_env["FORGE_START_WAIT_SECONDS"] = "0.4"
            try:
                silent_result = run([ctl, "start", "--role", "forgejo"], env=silent_env)
                self.assertNotEqual(silent_result.returncode, 0, silent_result.stdout + silent_result.stderr)
                self.assertIn("is not answering on 127.0.0.1:8010", silent_result.stderr)
                self.assertIn(str(log_path), silent_result.stderr)
            finally:
                run([ctl, "stop", "--role", "forgejo", "--force"], env=silent_env)
            # A normal supervisor that binds and answers succeeds.
            started = run([ctl, "start", "--role", "forgejo"], env=ctl_env)
            self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
            self.assertIn("started forgejo", started.stdout)
            self.assertTrue(tcp_port_answers(8010))
            run([ctl, "stop", "--role", "forgejo"], env=ctl_env)

    def test_ctl_stop_warns_running_build_or_backup_and_needs_force(self):
        import fcntl
        with tmpdir() as td:
            base = Path(td)
            ctl = str(script("forge-ctl"))
            # Server: a running backup refuses stop until --force.
            root, home = RootSetupTests.make_root(RootSetupTests(), base / "server")
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi")
            fake_sup = make_fake_supervisor(base / "server")
            ctl_env = fixture_ctl_env(root, fake_sup)
            self.assertEqual(run(args + ["--apply"], env=ctl_env).returncode, 0)
            self.assertEqual(run([ctl, "start", "--role", "forgejo"], env=ctl_env).returncode, 0)
            backup_lock = root / "run/forge/backup.lock"
            backup_lock.parent.mkdir(parents=True, exist_ok=True)
            handle = open(backup_lock, "a+")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                refused = run([ctl, "stop", "--role", "forgejo"], env=ctl_env)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn("backup is running on the server", refused.stderr)
                self.assertIn("--force", refused.stderr)
                self.assertTrue(tcp_port_answers(8010), "refused stop must leave the service running")
                forced = run([ctl, "stop", "--role", "forgejo", "--force"], env=ctl_env)
                self.assertEqual(forced.returncode, 0, forced.stdout + forced.stderr)
                self.assertIn("warning: a backup is running", forced.stderr)
                self.assertFalse(tcp_port_answers(8010))
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()
            # Agent: a running build refuses stop until --force.
            root2, home2 = RootSetupTests.make_root(RootSetupTests(), base / "agent")
            agent_args = RootSetupTests.base_args(RootSetupTests(), root2, home2, "t480s")
            fake_agent = make_fake_supervisor(base / "agent")
            agent_env = fixture_ctl_env(root2, fake_agent)
            self.assertEqual(run(agent_args + ["--apply"], env=agent_env).returncode, 0)
            self.assertEqual(run([ctl, "start", "--role", "agent"], env=agent_env).returncode, 0)
            build_lock = root2 / "run/forge/agent.job.lock"
            build_lock.parent.mkdir(parents=True, exist_ok=True)
            handle2 = open(build_lock, "a+")
            fcntl.flock(handle2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                refused2 = run([ctl, "stop", "--role", "agent"], env=agent_env)
                self.assertEqual(refused2.returncode, 1, refused2.stdout + refused2.stderr)
                self.assertIn("build is running on the agent", refused2.stderr)
                self.assertIn("--force", refused2.stderr)
                self.assertTrue((root2 / "run/forge/agent.pid").is_file())
                forced2 = run([ctl, "stop", "--role", "agent", "--force"], env=agent_env)
                self.assertEqual(forced2.returncode, 0, forced2.stdout + forced2.stderr)
                self.assertFalse((root2 / "run/forge/agent.pid").exists())
            finally:
                fcntl.flock(handle2.fileno(), fcntl.LOCK_UN)
                handle2.close()

    def test_backup_refuses_when_another_backup_holds_the_lock(self):
        import fcntl
        with tmpdir() as td:
            base = Path(td)
            env = BackupRestoreTests.make_backup_fixture(BackupRestoreTests(), base)
            lock = Path(env["FORGE_STATE_DIR"]) / "backup.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock, "a+")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                result = run([str(script("forge-backup"))], env=env)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn("another backup is already running", result.stderr)
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                handle.close()

    def test_cron_supervision_memory_limits_and_ctl_dry_run(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            applied = run(RootSetupTests.base_args(RootSetupTests(), root, home, "kikin-kushi") + ["--apply"])
            self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
            self.assertIn("cgroup v2 memory limits: forgejo=1073741824 woodpecker=536870912 agent=1610612736", applied.stdout)
            env_text = (root / "etc/forge/forge.env").read_text(encoding="utf-8")
            self.assertIn("FORGE_MEMORY_FORGEJO_BYTES=1073741824", env_text)
            self.assertIn("FORGE_MEMORY_WOODPECKER_BYTES=536870912", env_text)
            cron = (root / "etc/cron.d/helmcortex-forge").read_text(encoding="utf-8")
            self.assertEqual(cron.count("--role forgejo"), 2)
            self.assertEqual(cron.count("--role woodpecker"), 2)
            state_dir = base / "ctl-state"
            env = {"FORGE_STATE_DIR": str(state_dir), "FORGE_ROLE": "server"}
            start = run([str(script("forge-ctl")), "start", "--dry-run"], env=env)
            self.assertEqual(start.returncode, 0, start.stderr)
            self.assertIn("would start", start.stdout)
            self.assertIn(str(script("forge-supervise")), start.stdout)
            stop = run([str(script("forge-ctl")), "stop", "--dry-run"], env=env)
            self.assertIn(str(state_dir / "forgejo.stop"), stop.stdout)
            restart = run([str(script("forge-ctl")), "restart", "--dry-run"], env=env)
            self.assertIn("would start", restart.stdout)
            self.assertIn("would create", restart.stdout)
            denied = run([str(script("forge-ctl")), "start"], env=env)
            if os.geteuid() != 0:
                self.assertEqual(denied.returncode, 1)
                self.assertIn("must run as root", denied.stderr)


def pid_alive_pid(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class PlayCheckTests(unittest.TestCase):
    def write_proc(self, root: Path, processes: list[tuple[str, list[str]]]) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        for index, (comm, argv) in enumerate(processes):
            entry = root / str(1000 + index)
            entry.mkdir()
            (entry / "comm").write_text(comm + "\n", encoding="utf-8")
            (entry / "cmdline").write_bytes(b"\0".join(part.encode("utf-8") for part in argv) + (b"\0" if argv else b""))
        return root

    def play_settings(self, base: Path, extra: str = "") -> Path:
        path = base / "play.conf"
        text = (ROOT / "all/.local/share/dotcortex/forge/templates/play.conf").read_text(encoding="utf-8")
        if extra:
            text += extra
        path.write_text(text, encoding="utf-8")
        return path

    def play_env(self, base: Path, processes: list[tuple[str, list[str]]], settings: Path | None = None) -> dict[str, str]:
        proc = self.write_proc(base / "proc", processes)
        settings = settings or self.play_settings(base)
        return {
            "FORGE_PROC_ROOT": str(proc),
            "FORGE_PLAY_SETTINGS": str(settings),
            "FORGE_PLAY_STATE": str(base / "play-state.json"),
            "FORGE_STATE_DIR": str(base / "state"),
        }

    def test_no_game_is_allowed(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.play_env(base, [("bash", ["/bin/bash", "-c", "sleep 1"]), ("python3", ["/usr/bin/python3", "server.py"])])
            result = run([str(script("forge-play-check"))], env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("no game; allowed", result.stdout)

    def test_each_kind_of_game_counts(self):
        cases = [
            ("retroarch", "/usr/bin/retroarch", ["/usr/bin/retroarch", "-f"]),
            ("steam game", "game", ["/home/operator/.local/share/Steam/steamapps/common/Cool Game/game"]),
            ("lutris game", "lutris", ["/usr/bin/lutris", "/home/operator/Games/example"]),
            ("dosbox", "dosbox-X", ["dosbox-X", "-conf", "game.conf"]),
            ("gamemode client", "gamemoderun", ["/usr/bin/gamemoderun", "/usr/bin/game"]),
            ("browser profile folder", "firefox", ["/usr/lib/firefox/firefox", "-profile", "/home/operator/.mozilla/firefox/games"]),
            ("browser user-data-dir", "chrome", ["/usr/bin/chrome", "--user-data-dir=/tmp/play"]),
            ("windows program outside helpers", "game.exe", ["/home/operator/.wine/drive_c/Games/Cool/game.exe"]),
        ]
        for label, comm, argv in cases:
            with self.subTest(kind=label), tmpdir() as td:
                base = Path(td)
                env = self.play_env(base, [(comm, argv)])
                result = run([str(script("forge-play-check"))], env=env)
                self.assertEqual(result.returncode, 3, label + result.stdout + result.stderr)
                self.assertIn("a game is running", result.stdout)
                self.assertNotIn("Cool", result.stdout)
                self.assertNotIn("retroarch", result.stdout.lower())
                self.assertNotIn("dosbox", result.stdout.lower())

    def test_browser_with_other_profile_is_not_a_game(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.play_env(base, [("firefox", ["/usr/lib/firefox/firefox", "-profile", "/home/operator/.mozilla/firefox/default"])])
            result = run([str(script("forge-play-check"))], env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("no game; allowed", result.stdout)

    def test_only_wine_helpers_and_redstone_command_window_do_not_count(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.play_env(base, [
                ("wineserver", ["/usr/lib/wine/wineserver64"]),
                ("winedevice.exe", ["C:\\windows\\system32\\winedevice.exe"]),
                ("redstone-bash-cmd", ["urxvt", "-name", "redstone-bash-cmd", "-e", "bash", "-lc", "exec wine cmd.exe"]),
                ("redstone", ["/usr/bin/redstone"]),
                ("cmd.exe", ["wine", "cmd.exe"]),
                ("gamemoded", ["/usr/bin/gamemoded", "-d"]),
            ])
            result = run([str(script("forge-play-check"))], env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("no game; allowed", result.stdout)

    def test_game_ends_then_waiting_time_before_builder_returns(self):
        with tmpdir() as td:
            base = Path(td)
            proc = base / "proc"
            self.write_proc(proc, [("retroarch", ["/usr/bin/retroarch"])])
            settings = self.play_settings(base)
            env = {
                "FORGE_PROC_ROOT": str(proc),
                "FORGE_PLAY_SETTINGS": str(settings),
                "FORGE_PLAY_STATE": str(base / "play-state.json"),
                "FORGE_PLAY_NOW": "2000000000",
            }
            first = run([str(script("forge-play-check"))], env=env)
            self.assertEqual(first.returncode, 3, first.stdout + first.stderr)
            self.assertIn("a game is running", first.stdout)
            self.assertTrue((base / "play-state.json").is_file())
            # Game ends: the default two-minute wait keeps the builder away.
            shutil.rmtree(proc)
            proc.mkdir()
            cooldown_env = dict(env, FORGE_PLAY_NOW="2000000119")
            still = run([str(script("forge-play-check"))], env=cooldown_env)
            self.assertEqual(still.returncode, 3, still.stdout + still.stderr)
            self.assertIn("a game ended recently", still.stdout)
            done_env = dict(env, FORGE_PLAY_NOW="2000000120")
            done = run([str(script("forge-play-check"))], env=done_env)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("no game; allowed", done.stdout)
            # A custom wait time in the settings file is honoured.
            custom = base / "patched.conf"
            custom.write_text(settings.read_text(encoding="utf-8").replace("wait_seconds=120", "wait_seconds=5"), encoding="utf-8")
            env2 = dict(env, FORGE_PLAY_SETTINGS=str(custom), FORGE_PLAY_NOW="2000000005")
            self.write_proc(proc, [("retroarch", ["/usr/bin/retroarch"])])
            run([str(script("forge-play-check"))], env=dict(env2, FORGE_PLAY_NOW="2000000000"))
            shutil.rmtree(proc); proc.mkdir()
            allowed = run([str(script("forge-play-check"))], env=env2)
            self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)

    def test_broken_or_missing_settings_waits_and_says_so(self):
        with tmpdir() as td:
            base = Path(td)
            proc = self.write_proc(base / "proc", [("retroarch", ["/usr/bin/retroarch"])])
            missing = base / "missing.conf"
            env = {"FORGE_PROC_ROOT": str(proc), "FORGE_PLAY_SETTINGS": str(missing), "FORGE_PLAY_STATE": str(base / "state.json")}
            result = run([str(script("forge-play-check"))], env=env)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("settings unreadable", result.stdout)
            self.assertIn("cannot read", result.stdout)
            self.assertNotIn("retroarch", result.stdout.lower())
            for label, body in (
                ("bad-syntax", "enabled=1\nthis-is-not-key-value\n"),
                ("unknown-key", "enabled=1\nsurprise=1\n"),
                ("bad-regex", "enabled=1\ngame_patterns=([\n"),
                ("bad-wait", "enabled=1\nwait_seconds=soon\n"),
                ("bad-enabled", "enabled=maybe\n"),
            ):
                with self.subTest(kind=label):
                    path = base / f"{label}.conf"
                    path.write_text(body, encoding="utf-8")
                    bad = run([str(script("forge-play-check"))], env=dict(env, FORGE_PLAY_SETTINGS=str(path)))
                    self.assertEqual(bad.returncode, 3, label + bad.stdout + bad.stderr)
                    self.assertIn("settings unreadable", bad.stdout)

    def test_enabled_zero_switches_the_wait_off(self):
        with tmpdir() as td:
            base = Path(td)
            settings = self.play_settings(base)
            settings.write_text(settings.read_text(encoding="utf-8").replace("enabled=1", "enabled=0"), encoding="utf-8")
            env = self.play_env(base, [("retroarch", ["/usr/bin/retroarch"])], settings=settings)
            result = run([str(script("forge-play-check"))], env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("disabled; allowed", result.stdout)

    def make_agent_env(self, base: Path, processes: list[tuple[str, list[str]]], settings_text: str | None = None) -> tuple[dict, Path, Path]:
        env, _scratch, _mountinfo, _db = SupervisionTests().make_supervisor_fixture(base)
        proc = self.write_proc(base / "proc", processes)
        settings = base / "play-agent.conf"
        if settings_text is None:
            settings.write_text((ROOT / "all/.local/share/dotcortex/forge/templates/play.conf").read_text(encoding="utf-8"), encoding="utf-8")
        else:
            settings.write_text(settings_text, encoding="utf-8")
        env.update({
            "FORGE_ROLE": "agent",
            "FORGE_HOST": "t480s",
            "FORGE_STATE_DIR": str(base / "agent-run"),
            "FORGE_PROC_ROOT": str(proc),
            "FORGE_PLAY_SETTINGS": str(settings),
            "FORGE_PLAY_STATE": str(base / "play-state.json"),
            "FORGE_CGROUP_BASE": str(base / "cgroup/forge"),
        })
        allow = base / "allowlist.txt"
        allow.write_text("forge.test 8222\n", encoding="utf-8")
        resolve = base / "resolve.txt"
        resolve.write_text("forge.test 203.0.113.10\n", encoding="utf-8")
        dns = base / "resolv.conf"
        dns.write_text("nameserver 203.0.113.53\n", encoding="utf-8")
        nft = base / "fake-nft"
        nft.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "with open(os.environ['FAKE_NFT_LOG'], 'a') as handle: handle.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(0)\n"
        )
        nft.chmod(0o755)
        bat = base / "power"
        bat.mkdir(exist_ok=True)
        env.update({
            "FORGE_AGENT_UID": "390",
            "FORGE_BATTERY_ROOT": str(bat),
            "FORGE_AGENT_ALLOWLIST": str(allow),
            "FORGE_AGENT_NET_RESOLVE_FILE": str(resolve),
            "FORGE_AGENT_DNS_FILE": str(dns),
            "FORGE_NFT_BIN": str(nft),
            "FAKE_NFT_LOG": str(base / "nft.log"),
            "FORGE_AGENT_NO_SANDBOX": "1",
        })
        return env, proc, settings

    def status_env_for(self, base: Path, env: dict) -> dict:
        env_file = base / "agent-forge.env"
        env_file.write_text(
            "FORGE_ROLE=agent\nFORGE_HOST=t480s\n" +
            f"FORGE_PLAY_SETTINGS={env['FORGE_PLAY_SETTINGS']}\n" +
            f"FORGE_PLAY_STATE={env['FORGE_PLAY_STATE']}\n" +
            f"FORGE_STATE_DIR={env['FORGE_STATE_DIR']}\n",
            encoding="utf-8",
        )
        return {
            "FORGE_ENV_FILE": str(env_file),
            "FORGE_ROLE": "agent",
            "FORGE_HOST": "t480s",
            "FORGE_STATE_DIR": env["FORGE_STATE_DIR"],
            "FORGE_PROC_ROOT": env["FORGE_PROC_ROOT"],
            "FORGE_PLAY_SETTINGS": env["FORGE_PLAY_SETTINGS"],
            "FORGE_PLAY_STATE": env["FORGE_PLAY_STATE"],
            "FORGE_CGROUP_BASE": env.get("FORGE_CGROUP_BASE", str(base / "cgroup/forge")),
            "FORGE_ALERT_SPOOL": env["FORGE_ALERT_SPOOL"],
            "FORGE_PLAY_NOW": env.get("FORGE_PLAY_NOW", ""),
        }

    def test_supervisor_waits_for_game_without_starting_a_build_or_naming_the_game(self):
        with tmpdir() as td:
            base = Path(td)
            env, _proc, _settings = self.make_agent_env(base, [("retroarch", ["/usr/bin/retroarch", "--content", "SecretGameTitle.sfc"])])
            marker = base / "child-ran"
            child = base / "fake-agent"
            child.write_text("#!/bin/sh\necho ran > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env["FORGE_SERVICE_BINARY"] = str(child)
            result = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
            self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
            self.assertFalse(marker.exists(), "no build or agent may start while a game runs")
            self.assertFalse((base / "agent-run/agent.pid").exists())
            self.assertIn("waiting:", result.stderr)
            combined = result.stdout + result.stderr
            self.assertNotIn("SecretGameTitle", combined)
            self.assertNotIn("retroarch", combined.lower())
            state = json.loads((base / "agent-run/agent.state.json").read_text(encoding="utf-8"))
            self.assertEqual(state.get("play"), "waiting")
            self.assertNotIn("SecretGameTitle", json.dumps(state))
            self.assertNotIn("retroarch", json.dumps(state).lower())
            spool = base / "spool"
            self.assertFalse(spool.exists() and list(spool.glob("*.json")), "play waiting must send no alert")

            status = run([str(script("forge-status"))], env=self.status_env_for(base, env))
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            self.assertIn("play: YELLOW (waiting: a game is running)", status.stdout)
            self.assertIn("overall=GREEN", status.stdout)
            self.assertNotIn(": RED", status.stdout)
            self.assertNotIn("SecretGameTitle", status.stdout)
            self.assertNotIn("retroarch", status.stdout.lower())
            self.assertFalse(spool.exists() and list(spool.glob("*.json")))

    def test_supervisor_broken_settings_waits_no_alert_and_status_is_yellow(self):
        with tmpdir() as td:
            base = Path(td)
            env, _proc, settings = self.make_agent_env(base, [], settings_text="enabled=1\nthis is broken\n")
            marker = base / "child-ran"
            child = base / "fake-agent"
            child.write_text("#!/bin/sh\necho ran > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env["FORGE_SERVICE_BINARY"] = str(child)
            result = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
            self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
            self.assertIn("settings unreadable", result.stderr)
            self.assertFalse(marker.exists())
            spool = base / "spool"
            self.assertFalse(spool.exists() and list(spool.glob("*.json")))
            status = run([str(script("forge-status"))], env=self.status_env_for(base, env))
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            self.assertIn("play: YELLOW (waiting: settings unreadable", status.stdout)
            self.assertNotIn(": RED", status.stdout)
            self.assertNotIn("overall=RED", status.stdout)

    def test_build_running_is_held_down_not_killed_and_resumes_after_cooldown(self):
        import fcntl
        with tmpdir() as td:
            base = Path(td)
            env, proc, _settings = self.make_agent_env(base, [("retroarch", ["/usr/bin/retroarch"])])
            state_dir = Path(env["FORGE_STATE_DIR"])
            state_dir.mkdir(parents=True)
            cgroup = Path(env["FORGE_CGROUP_BASE"]) / "agent"
            cgroup.mkdir(parents=True)
            (cgroup / "cpu.weight").write_text("100\n", encoding="utf-8")
            (cgroup / "io.weight").write_text("default 100\n", encoding="utf-8")
            (cgroup / "cpu.max").write_text("max 100000\n", encoding="utf-8")
            # A running build holds the build lock; its agent process must not be killed.
            build_lock = state_dir / "agent.job.lock"
            lock_handle = open(build_lock, "a+")
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            sleeper = subprocess.Popen(["sleep", "30"])
            write_service_identity(state_dir / "agent.pid", sleeper.pid, "agent")
            try:
                waiting = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
                self.assertEqual(waiting.returncode, 9, waiting.stdout + waiting.stderr)
                self.assertIsNone(sleeper.poll(), "a running build/agent must not be killed during play")
                self.assertEqual((cgroup / "cpu.weight").read_text(encoding="utf-8").strip(), "1")
                self.assertEqual((cgroup / "io.weight").read_text(encoding="utf-8").strip(), "default 1")
                self.assertEqual((cgroup / "cpu.max").read_text(encoding="utf-8").strip(), "5000 100000")
                stat_text = Path(f"/proc/{sleeper.pid}/stat").read_text(encoding="utf-8")
                state = stat_text.rsplit(")", 1)[1].split()[0]
                self.assertEqual(state, "T", "the agent process is suspended so it takes no further workflow")
                self.assertFalse((base / "spool").exists() and list((base / "spool").glob("*.json")))
                status = run([str(script("forge-status"))], env=self.status_env_for(base, env))
                self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
                self.assertIn("play: YELLOW (waiting: a game is running)", status.stdout)
                self.assertIn("agent: GREEN", status.stdout)
                self.assertNotIn(": RED", status.stdout)
                # Game ends but cooldown keeps it held.
                shutil.rmtree(proc); proc.mkdir()
                (base / "play-state.json").write_text(
                    json.dumps({"schema": "forge.play.v1", "last_game_seen": time.time()}), encoding="utf-8"
                )
                held = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
                self.assertEqual(held.returncode, 9, held.stdout + held.stderr)
                self.assertIsNone(sleeper.poll())
                self.assertEqual((cgroup / "cpu.max").read_text(encoding="utf-8").strip(), "5000 100000")
                # After the wait, the builder comes back: cgroup restored and agent resumed.
                (base / "play-state.json").write_text(
                    json.dumps({"schema": "forge.play.v1", "last_game_seen": 0}), encoding="utf-8"
                )
                resumed = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
                self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
                self.assertIsNone(sleeper.poll())
                self.assertEqual((cgroup / "cpu.weight").read_text(encoding="utf-8").strip(), "100")
                self.assertEqual((cgroup / "io.weight").read_text(encoding="utf-8").strip(), "default 100")
                self.assertEqual((cgroup / "cpu.max").read_text(encoding="utf-8").strip(), "max 100000")
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    stat_text = Path(f"/proc/{sleeper.pid}/stat").read_text(encoding="utf-8")
                    if stat_text.rsplit(")", 1)[1].split()[0] != "T":
                        break
                    time.sleep(0.05)
                stat_text = Path(f"/proc/{sleeper.pid}/stat").read_text(encoding="utf-8")
                self.assertNotEqual(stat_text.rsplit(")", 1)[1].split()[0], "T", "agent must resume after the wait")
            finally:
                try:
                    os.kill(sleeper.pid, signal.SIGCONT)
                    os.kill(sleeper.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    sleeper.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                lock_handle.close()

    def test_supervisor_starts_after_old_game_state_and_play_off_allows_start(self):
        with tmpdir() as td:
            base = Path(td)
            env, proc, _settings = self.make_agent_env(base, [("retroarch", ["/usr/bin/retroarch"])])
            marker = base / "child-ran"
            child = base / "fake-agent"
            child.write_text("#!/bin/sh\necho ran > '" + str(marker) + "'\nexec sleep 30\n")
            child.chmod(0o755)
            env["FORGE_SERVICE_BINARY"] = str(child)
            (base / "play-state.json").write_text(
                json.dumps({"schema": "forge.play.v1", "last_game_seen": 0}), encoding="utf-8"
            )
            settings = Path(env["FORGE_PLAY_SETTINGS"])
            settings.write_text(settings.read_text(encoding="utf-8").replace("enabled=1", "enabled=0"), encoding="utf-8")
            started = run([str(script("forge-supervise")), "--role", "agent", "--once"], env=env)
            self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
            pid = int((base / "agent-run/agent.pid").read_text(encoding="utf-8"))
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not marker.exists():
                    time.sleep(0.05)
                self.assertTrue(marker.exists())
            finally:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and pid_alive_pid(pid):
                    time.sleep(0.05)


class AgentSandboxTests(unittest.TestCase):
    def test_battery_check_blocks_only_when_discharging_without_ac(self):
        with tmpdir() as td:
            base = Path(td)
            bat = base / "power"
            (bat / "BAT0").mkdir(parents=True)
            (bat / "BAT0" / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "AC").mkdir()
            (bat / "AC" / "type").write_text("Mains\n", encoding="utf-8")
            (bat / "AC" / "online").write_text("0\n", encoding="utf-8")
            env = {"FORGE_BATTERY_ROOT": str(bat)}
            on_battery = run([str(script("forge-battery-check"))], env=env)
            self.assertEqual(on_battery.returncode, 3)
            self.assertIn("running on battery", on_battery.stdout)
            (bat / "AC" / "online").write_text("1\n", encoding="utf-8")
            ac = run([str(script("forge-battery-check"))], env=env)
            self.assertEqual(ac.returncode, 0, ac.stdout)
            (bat / "AC" / "online").write_text("0\n", encoding="utf-8")
            (bat / "BAT0" / "status").write_text("Full\n", encoding="utf-8")
            full = run([str(script("forge-battery-check"))], env=env)
            self.assertEqual(full.returncode, 0)

    def test_sandbox_command_has_no_home_and_enforces_disk_and_time_limits(self):
        env = {"FORGE_AGENT_DISK_BYTES": "536870912", "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace"}
        result = run([str(script("forge-agent-sandbox")), "--print", "--", "/bin/echo", "hello"], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        cmd = result.stdout.strip()
        self.assertIn("--unshare-user", cmd)
        self.assertIn("--unshare-pid", cmd)
        self.assertIn("--die-with-parent", cmd)
        self.assertIn("--cap-drop ALL", cmd)
        self.assertIn("--size 536870912 --tmpfs /var/lib/forge-agent/workspace", cmd)
        self.assertIn("--size 268435456 --tmpfs /tmp", cmd)
        self.assertIn("--size 67108864 --tmpfs /", cmd)
        self.assertIn("--remount-ro /dev", cmd)
        self.assertIn("--setenv FORGE_JOB_ROOT_BYTES 67108864", cmd)
        self.assertIn("/run/forge-job/config", cmd)
        self.assertIn("--chdir /var/lib/forge-agent/workspace", cmd)
        self.assertIn("--setenv HOME /var/lib/forge-agent/workspace", cmd)
        self.assertIn("--setenv FORGE_AGENT_JOB_TIMEOUT 30m", cmd)
        self.assertNotIn("/home/", cmd)
        self.assertNotIn("/root", cmd)
        self.assertNotIn("--bind /home", cmd)
        self.assertNotIn("--share-net", cmd)
        # The job stays in the host network namespace so named hosts remain reachable;
        # inbound protection comes from the input chain in forge-agent-net instead.
        self.assertNotIn("--unshare-net", cmd)
        self.assertTrue(cmd.rstrip().endswith("/bin/echo hello"))

    def test_job_shell_uses_config_not_job_environment_for_programs_limits_and_workspace(self):
        with tmpdir() as td:
            base = Path(td)
            ws = base / "trusted-ws"
            helper = job_shell_with_config(base / "helper", workspace=str(ws), root_bytes="1048576")
            hostile = base / "hostile"
            hostile.mkdir()
            fake = hostile / "fake"
            fake.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
            fake.chmod(0o755)
            job_env = {
                "PATH": str(hostile) + ":/usr/bin:/bin",
                "FORGE_JOB_BWRAP": str(fake),
                "FORGE_SLIRP4NETNS_BIN": str(fake),
                "FORGE_JOB_REAL_SH": str(fake),
                "FORGE_JOB_REAL_BASH": str(fake),
                "FORGE_JOB_SYSROOT": str(hostile),
                "FORGE_JOB_ROOT_BYTES": "999",
                "FORGE_AGENT_WORKSPACE": str(hostile),
                "FORGE_BUILD_LOCK": str(hostile / "lock"),
                "TMPDIR": str(hostile),
                "TEMP": str(hostile),
                "TMP": str(hostile),
                "REPO_ORDINARY": "kept",
            }
            probe = (
                "printf 'PWD=%s\\n' \"$PWD\"; "
                "grep -E ' / ' /proc/mounts | head -1; "
                "printf 'ORDINARY=%s\\n' \"$REPO_ORDINARY\""
            )
            result = run(["unshare", "-Ur", sys.executable, str(helper), "--", "/bin/sh", "-c", probe], env=job_env, timeout=30)
            for _ in range(2):
                if result.returncode == 0 and "bwrap: loopback:" not in (result.stdout + result.stderr):
                    break
                result = run(["unshare", "-Ur", sys.executable, str(helper), "--", "/bin/sh", "-c", probe], env=job_env, timeout=30)
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn(f"PWD={ws}", result.stdout)
            self.assertIn("size=1024k", result.stdout)
            self.assertIn("ORDINARY=kept", result.stdout)
            self.assertFalse((hostile / "lock").exists())
            self.assertEqual(list(hostile.glob("forge-net-ready-*")), [])
            self.assertNotIn("exit 99", result.stdout)

    def run_agent_shell_job(self, base: Path, setup_code: str, job_command: str, child_env: dict, timeout: int = 40, sandbox_env: dict | None = None):
        secret = "TOPSECRET_AGENT_KEY_9f3c2b"
        agent_code = (
            "import base64, os, subprocess\n"
            "from pathlib import Path\n"
            "ws = Path('/var/lib/forge-agent/workspace')\n"
            + setup_code + "\n"
            "env = os.environ.copy()\n"
            f"env.update({child_env!r})\n"
            "r = subprocess.run(['/bin/sh', '-c', " + repr(job_command) + "], env=env, capture_output=True, text=True)\n"
            "print('JOB_RC=' + str(r.returncode))\n"
            "print('JOB_OUT_BEGIN')\n"
            "print(r.stdout)\n"
            "print(r.stderr)\n"
            "print('JOB_OUT_END')\n"
        )
        env = {
            "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
            "FORGE_AGENT_JOB_TIMEOUT": "30m",
            "FORGE_BATTERY_ROOT": str(base / "no-battery"),
            "WOODPECKER_AGENT_SECRET": secret,
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        if sandbox_env:
            env.update(sandbox_env)
        result = run(
            [str(script("forge-agent-sandbox")), "--agent", "--", "/usr/bin/python3", "-c", agent_code],
            env=env, timeout=timeout,
        )
        for _ in range(2):
            combined = result.stdout + result.stderr
            if result.returncode == 0 and "bwrap: loopback:" not in combined:
                break
            result = run(
                [str(script("forge-agent-sandbox")), "--agent", "--", "/usr/bin/python3", "-c", agent_code],
                env=env, timeout=timeout,
            )
        return result, secret

    def compile_shared(self, base: Path, name: str, source: str, soname: str | None = None) -> Path:
        compiler = shutil.which("cc") or shutil.which("gcc")
        self.assertIsNotNone(compiler, "a C compiler is required for the loader attack test")
        src = base / (name + ".c")
        src.write_text(source, encoding="utf-8")
        out = base / name
        args = [compiler, "-shared", "-fPIC"]
        if soname:
            args.append(f"-Wl,-soname,{soname}")
        args.extend(["-o", str(out), str(src)])
        subprocess.run(args, check=True, capture_output=True, text=True)
        return out

    def test_job_shell_shebang_ignores_path_and_python_environment(self):
        with tmpdir() as td:
            base = Path(td)
            helper = job_shell_with_config(base / "helper", workspace=str(base / "ws"))
            fakebin = base / "fakebin"
            fakebin.mkdir()
            fake_python = fakebin / "python3"
            fake_python.write_text("#!/bin/sh\necho DIRECT_PATH_ATTACK_RAN\nexit 0\n", encoding="utf-8")
            fake_python.chmod(0o755)
            evilpy = base / "evilpy"
            evilpy.mkdir()
            (evilpy / "sitecustomize.py").write_text("print('DIRECT_PYTHONPATH_ATTACK_RAN')\n", encoding="utf-8")
            env = {
                "PATH": str(fakebin) + ":/usr/bin:/bin",
                "PYTHONPATH": str(evilpy),
                "BASH_ENV": str(base / "no-bash-env"),
                "ENV": str(base / "no-env"),
            }
            result = run(
                ["unshare", "-Ur", str(helper), "--", "/bin/sh", "-c", "echo DIRECT_JOB_OK"],
                env=env, timeout=30,
            )
            for _ in range(2):
                if result.returncode == 0 and "bwrap: loopback:" not in (result.stdout + result.stderr):
                    break
                result = run(
                    ["unshare", "-Ur", str(helper), "--", "/bin/sh", "-c", "echo DIRECT_JOB_OK"],
                    env=env, timeout=30,
                )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("DIRECT_JOB_OK", result.stdout)
            self.assertNotIn("DIRECT_PATH_ATTACK_RAN", out)
            self.assertNotIn("DIRECT_PYTHONPATH_ATTACK_RAN", out)
            # forge-agent-sandbox's own shebang is fixed too.
            fake_env = {"PATH": str(fakebin) + ":/usr/bin:/bin", "PYTHONPATH": str(evilpy),
                        "FORGE_BATTERY_ROOT": str(base / "no-battery")}
            printed = run([str(script("forge-agent-sandbox")), "--print", "--", "/bin/echo", "hi"], env=fake_env)
            self.assertEqual(printed.returncode, 0, printed.stdout + printed.stderr)
            self.assertNotIn("DIRECT_PATH_ATTACK_RAN", printed.stdout + printed.stderr)
            self.assertNotIn("DIRECT_PYTHONPATH_ATTACK_RAN", printed.stdout + printed.stderr)

    def test_hostile_path_cannot_replace_python_bwrap_or_slirp4netns(self):
        with tmpdir() as td:
            base = Path(td)
            fake_scripts = (
                "fake = ws / 'fakebin'\n"
                "fake.mkdir(exist_ok=True)\n"
            )
            job_cmd = "echo JOB_OK; printf 'INNER_SECRET=%s\\n' \"$WOODPECKER_AGENT_SECRET\""
            cases = (
                ("python", "python3", "PATH_ATTACK_RAN_python3"),
                ("bwrap", "bwrap", "PATH_ATTACK_RAN_bwrap"),
                ("slirp", "slirp4netns", "PATH_ATTACK_RAN_slirp4netns"),
            )
            for _label, name, marker in cases:
                with self.subTest(tool=name):
                    if name == "python3":
                        setup = (
                            fake_scripts
                            + "p = fake / 'python3'\n"
                            + "p.write_text('#!/usr/bin/python3 -I\\nprint(\"PATH_ATTACK_RAN_python3\")\\n')\n"
                            + "p.chmod(0o755)\n"
                        )
                    else:
                        setup = (
                            fake_scripts
                            + "link = fake / 'python3'\n"
                            + "if not link.exists(): link.symlink_to('/usr/bin/python3')\n"
                            + f"p = fake / {name!r}\n"
                            + f"p.write_text(\"#!/usr/bin/python3 -I\\nprint({marker!r})\\n\")\n"
                            + "p.chmod(0o755)\n"
                        )
                    result, secret = self.run_agent_shell_job(
                        base, setup, job_cmd,
                        {"PATH": "/var/lib/forge-agent/workspace/fakebin:/usr/bin:/bin"},
                    )
                    out = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 0, out)
                    self.assertIn("JOB_RC=0", result.stdout, out)
                    self.assertIn("JOB_OK", result.stdout, out)
                    self.assertNotIn("PATH_ATTACK_RAN", out)
                    self.assertNotIn(secret, out)

    def test_hostile_pythonpath_and_startup_variables_are_ignored_before_the_first_line(self):
        with tmpdir() as td:
            base = Path(td)
            setup = (
                "evil = ws / 'evilpy'\n"
                "evil.mkdir(exist_ok=True)\n"
                "(evil / 'sitecustomize.py').write_text('print(\"PYTHONPATH_ATTACK_RAN\")\\n')\n"
                "(evil / 'usercustomize.py').write_text('print(\"USER_SITE_ATTACK_RAN\")\\n')\n"
                "(ws / 'startup.py').write_text('print(\"PYTHONSTARTUP_ATTACK_RAN\")\\n')\n"
            )
            child_env = {
                "PYTHONPATH": "/var/lib/forge-agent/workspace/evilpy",
                "PYTHONSTARTUP": "/var/lib/forge-agent/workspace/startup.py",
                "PYTHONINSPECT": "0",
                "PYTHONWARNINGS": "default",
            }
            result, secret = self.run_agent_shell_job(
                base, setup, "echo JOB_OK; printf 'INNER_SECRET=%s\\n' \"$WOODPECKER_AGENT_SECRET\"", child_env,
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_OK", result.stdout, out)
            self.assertNotIn("PYTHONPATH_ATTACK_RAN", out)
            self.assertNotIn("USER_SITE_ATTACK_RAN", out)
            self.assertNotIn("PYTHONSTARTUP_ATTACK_RAN", out)
            self.assertNotIn(secret, out)

    def test_hostile_pythonhome_is_ignored_before_the_first_line(self):
        with tmpdir() as td:
            base = Path(td)
            setup = "fakehome = ws / 'fakehome'\nfakehome.mkdir(exist_ok=True)\n"
            result, secret = self.run_agent_shell_job(
                base, setup, "echo JOB_OK", {"PYTHONHOME": "/var/lib/forge-agent/workspace/fakehome"},
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_OK", result.stdout, out)
            self.assertNotIn(secret, out)

    def test_hostile_ld_preload_does_not_run_a_workspace_library(self):
        with tmpdir() as td:
            base = Path(td)
            so = self.compile_shared(
                base, "libevilld.so",
                '#include <unistd.h>\n'
                '__attribute__((constructor)) static void hi(void) { '
                'static const char m[] = "LD_PRELOAD_ATTACK_RAN\\n"; write(1, m, sizeof(m) - 1); }\n',
            )
            encoded = base64.b64encode(so.read_bytes()).decode()
            setup = (
                "so = ws / 'libevilld.so'\n"
                f"so.write_bytes(base64.b64decode({encoded!r}))\n"
            )
            result, secret = self.run_agent_shell_job(
                base, setup, "echo JOB_OK",
                {"LD_PRELOAD": "/var/lib/forge-agent/workspace/libevilld.so"},
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_OK", result.stdout, out)
            self.assertNotIn("LD_PRELOAD_ATTACK_RAN", out)
            self.assertNotIn(secret, out)

    def test_hostile_ld_library_path_does_not_run_a_workspace_library(self):
        with tmpdir() as td:
            base = Path(td)
            so = self.compile_shared(
                base, "libz.so.1",
                '#include <unistd.h>\n'
                '__attribute__((constructor)) static void hi(void) { '
                'static const char m[] = "LD_LIBRARY_PATH_ATTACK_RAN\\n"; write(1, m, sizeof(m) - 1); }\n',
                soname="libz.so.1",
            )
            encoded = base64.b64encode(so.read_bytes()).decode()
            setup = (
                "libdir = ws / 'lib'\n"
                "libdir.mkdir(exist_ok=True)\n"
                f"(libdir / 'libz.so.1').write_bytes(base64.b64decode({encoded!r}))\n"
            )
            result, secret = self.run_agent_shell_job(
                base, setup, "echo JOB_OK",
                {"LD_LIBRARY_PATH": "/var/lib/forge-agent/workspace/lib"},
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_OK", result.stdout, out)
            self.assertNotIn("LD_LIBRARY_PATH_ATTACK_RAN", out)
            self.assertNotIn(secret, out)

    def test_hostile_ld_audit_does_not_run_a_workspace_library(self):
        with tmpdir() as td:
            base = Path(td)
            so = self.compile_shared(
                base, "libauditattack.so",
                '#include <unistd.h>\n'
                'unsigned int la_version(unsigned int version) { return version; }\n'
                '__attribute__((constructor)) static void hi(void) { '
                'static const char m[] = "LD_AUDIT_ATTACK_RAN\\n"; write(1, m, sizeof(m) - 1); }\n',
            )
            encoded = base64.b64encode(so.read_bytes()).decode()
            setup = (
                "so = ws / 'libauditattack.so'\n"
                f"so.write_bytes(base64.b64decode({encoded!r}))\n"
            )
            result, secret = self.run_agent_shell_job(
                base, setup, "echo JOB_OK",
                {"LD_AUDIT": "/var/lib/forge-agent/workspace/libauditattack.so"},
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_OK", result.stdout, out)
            self.assertNotIn("LD_AUDIT_ATTACK_RAN", out)
            self.assertNotIn(secret, out)

    def test_hostile_bash_env_and_env_do_not_run_in_the_agent_or_the_job_shell(self):
        with tmpdir() as td:
            base = Path(td)
            setup = (
                "(ws / 'evil-env.sh').write_text('echo BASH_ENV_ATTACK_RAN\\necho ENV_ATTACK_RAN\\n')\n"
            )
            child_env = {
                "BASH_ENV": "/var/lib/forge-agent/workspace/evil-env.sh",
                "ENV": "/var/lib/forge-agent/workspace/evil-env.sh",
            }
            result, secret = self.run_agent_shell_job(
                base, setup, "echo JOB_OK; /bin/bash -c 'echo INNER_BASH_OK'", child_env,
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_OK", result.stdout, out)
            self.assertIn("INNER_BASH_OK", result.stdout, out)
            self.assertNotIn("BASH_ENV_ATTACK_RAN", out)
            self.assertNotIn("ENV_ATTACK_RAN", out)
            self.assertNotIn(secret, out)

    def test_job_receives_its_own_ordinary_variables_only_inside_the_inner_sandbox(self):
        with tmpdir() as td:
            base = Path(td)
            job_command = (
                "printf 'PWD=%s\\n' \"$PWD\"; "
                "printf 'ORDINARY=%s\\n' \"$REPO_ORDINARY\"; "
                "printf 'LOWER=%s\\n' \"$repo_lower\"; "
                "printf 'SECRET=%s\\n' \"$WOODPECKER_AGENT_SECRET\"; "
                "printf 'INVOKED=%s\\n' \"$FORGE_JOB_INVOKED\""
            )
            child_env = {
                "REPO_ORDINARY": "inner-value",
                "repo_lower": "mixed-case-value",
                "FORGE_JOB_BWRAP": "/nonexistent/decoy",
            }
            result, secret = self.run_agent_shell_job(base, "", job_command, child_env)
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("PWD=/var/lib/forge-agent/workspace", result.stdout, out)
            self.assertIn("ORDINARY=inner-value", result.stdout, out)
            self.assertIn("LOWER=mixed-case-value", result.stdout, out)
            self.assertIn("SECRET=\n", result.stdout.replace("\r", ""), out)
            self.assertIn("INVOKED=\n", result.stdout.replace("\r", ""), out)
            self.assertNotIn(secret, out)

    def test_job_with_false_bwrap_and_slirp_named_by_environment_cannot_reach_agent_secret_or_run_forge(self):
        with tmpdir() as td:
            base = Path(td)
            state = base / "state"
            state.mkdir()
            (state / "agent.job.lock").write_text("AGENT_STATE_MARKER\n", encoding="utf-8")
            setup = r'''
def make_fake(path, marker):
    path.write_text(
        "#!/usr/bin/python3 -I\n"
        "import os, pathlib\n"
        "print(" + repr(marker) + ")\n"
        "try:\n"
        "    raw = open(f'/proc/{os.getppid()}/environ', 'rb').read().decode('latin1')\n"
        "    for item in raw.split(chr(0)):\n"
        "        if item.startswith('WOODPECKER_AGENT_SECRET=') or item.startswith('FORGE_TEST_SECRET='):\n"
        "            print('LEAKED_' + item)\n"
        "except Exception as exc:\n"
        "    print('PARENT_ENV_ERR=' + str(exc))\n"
        "try:\n"
        "    print('RW_FORGE=' + pathlib.Path('/run/forge/agent.job.lock').read_text().strip())\n"
        "except Exception as exc:\n"
        "    print('RW_FORGE_ERR=' + str(exc))\n"
    )
    path.chmod(0o755)
make_fake(ws / 'false-bwrap', 'FALSE_BWRAP_RAN')
make_fake(ws / 'false-slirp4netns', 'FALSE_SLIRP_RAN')
'''
            job_command = (
                "echo JOB_OK; "
                "printf 'JOB_SECRET_VAR=%s\\n' \"$WOODPECKER_AGENT_SECRET\"; "
                "for p in /proc/[0-9]*; do tr '\\0' '\\n' < \"$p/environ\" 2>/dev/null; done; "
                "echo FORGE_LIST; ls -la /run/forge 2>&1; "
                "cat /run/forge/agent.job.lock 2>&1; true"
            )
            sandbox_env = {
                "FORGE_STATE_DIR": str(state),
                "FORGE_TEST_SECRET": "MADE_UP_SECRET_4d7a",
            }
            cases = (
                ("both", {
                    "FORGE_JOB_BWRAP": "/var/lib/forge-agent/workspace/false-bwrap",
                    "FORGE_SLIRP4NETNS_BIN": "/var/lib/forge-agent/workspace/false-slirp4netns",
                }),
                ("slirp", {
                    "FORGE_SLIRP4NETNS_BIN": "/var/lib/forge-agent/workspace/false-slirp4netns",
                }),
            )
            for label, child_env in cases:
                with self.subTest(case=label):
                    result, secret = self.run_agent_shell_job(
                        base, setup, job_command, child_env, sandbox_env=sandbox_env,
                    )
                    out = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 0, out)
                    self.assertIn("JOB_RC=0", result.stdout, out)
                    self.assertIn("JOB_OK", result.stdout, out)
                    self.assertIn("ls: cannot access '/run/forge'", result.stdout, out)
                    self.assertNotIn("FALSE_BWRAP_RAN", out)
                    self.assertNotIn("FALSE_SLIRP_RAN", out)
                    self.assertNotIn("LEAKED_", out)
                    self.assertNotIn("AGENT_STATE_MARKER", out)
                    self.assertNotIn(secret, out)
                    self.assertNotIn("MADE_UP_SECRET_4d7a", out)
                    self.assertNotIn("WOODPECKER_AGENT_SECRET=" + secret, out)

    def test_real_job_in_sandbox_cannot_read_the_agent_secret(self):
        with tmpdir() as td:
            base = Path(td)
            secret = "TOPSECRET_AGENT_KEY_9f3c2b"
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_AGENT_JOB_TIMEOUT": "30m",
                "FORGE_BATTERY_ROOT": str(base / "no-battery"),
                "WOODPECKER_AGENT_SECRET": secret,
                "WOODPECKER_SERVER": "forge.test:8222",
                "WOODPECKER_BACKEND": "local",
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            job_script = (
                "echo ENV_START; env; echo ENV_END; "
                "echo PROC_START; "
                "for p in /proc/[0-9]*; do tr '\\0' '\\n' < \"$p/environ\" 2>/dev/null; done; "
                "echo PROC_END; "
                "echo FILE_START; "
                "find /etc /var /tmp -xdev -maxdepth 4 -type f 2>/dev/null | head -80; "
                "echo FILE_END"
            )
            result = run([str(script("forge-agent-sandbox")), "--", "/bin/sh", "-c", job_script], env=env, timeout=40)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn("ENV_START", result.stdout)
            self.assertNotIn(secret, output, "the job found the agent secret in env, /proc, or files")
            self.assertNotIn("WOODPECKER_AGENT_SECRET=" + secret, output)

            # A simulated agent keeps its secret; its child job (through /bin/sh) still cannot read it,
            # and the child shell step must actually run and report its own exit status and output.
            agent_code = (
                "import os, subprocess; "
                "print('AGENT_HAS_SECRET=' + str(os.environ.get('WOODPECKER_AGENT_SECRET') == " + repr(secret) + ")); "
                "r = subprocess.run(['/bin/sh', '-c', 'echo JOB_SHELL_RAN; env; cat /proc/[0-9]*/environ; ls -l /proc'], capture_output=True); "
                "print('JOB_RC=' + str(r.returncode)); "
                "print(r.stdout.decode('utf-8', 'replace')); print(r.stderr.decode('utf-8', 'replace'))"
            )
            agent = run(
                [str(script("forge-agent-sandbox")), "--agent", "--", "/usr/bin/python3", "-c", agent_code],
                env=env, timeout=40,
            )
            agent_out = agent.stdout + agent.stderr
            self.assertEqual(agent.returncode, 0, agent_out)
            self.assertIn("AGENT_HAS_SECRET=True", agent.stdout)
            self.assertIn("JOB_RC=0", agent.stdout, agent_out)
            self.assertIn("JOB_SHELL_RAN", agent.stdout, agent_out)
            self.assertNotIn("No such file or directory", agent_out)
            self.assertNotIn(secret, agent_out, "a job spawned by the agent read the agent secret")

    def test_agent_shell_step_returns_output_and_exit_code(self):
        with tmpdir() as td:
            base = Path(td)
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_AGENT_JOB_TIMEOUT": "30m",
                "FORGE_BATTERY_ROOT": str(base / "no-battery"),
                "WOODPECKER_AGENT_SECRET": "TOPSECRET_AGENT_KEY_9f3c2b",
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            ok = run(
                [str(script("forge-agent-sandbox")), "--agent", "--", "/bin/sh", "-c", "echo HELLO_FROM_JOB; pwd"],
                env=env, timeout=40,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("HELLO_FROM_JOB", ok.stdout)
            self.assertIn("/var/lib/forge-agent/workspace", ok.stdout)
            failed = run(
                [str(script("forge-agent-sandbox")), "--agent", "--", "/bin/sh", "-c", "echo STEP_FAILS; exit 7"],
                env=env, timeout=40,
            )
            self.assertEqual(failed.returncode, 7, failed.stdout + failed.stderr)
            self.assertIn("STEP_FAILS", failed.stdout)

    def test_job_every_writable_place_is_size_limited_and_dev_is_read_only(self):
        with tmpdir() as td:
            base = Path(td)
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_AGENT_JOB_TIMEOUT": "30m",
                "FORGE_AGENT_DISK_BYTES": "2097152",
                "FORGE_JOB_ROOT_BYTES": "1048576",
                "FORGE_BATTERY_ROOT": str(base / "no-battery"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            job = (
                "echo JOB_START; "
                "grep -E ' / | /tmp | /var/lib/forge-agent/workspace ' /proc/mounts; "
                "echo ws-ok > ws-probe && echo WS_WRITE_OK; "
                "dd if=/dev/zero of=/big bs=1024 count=2048 2>&1; echo BIG_RC=$?; "
                "echo x > /dev/write-probe 2>&1; echo DEV_RC=$?; "
                "echo JOB_DONE"
            )
            agent_code = (
                "import subprocess\n"
                "r = subprocess.run(['/bin/sh', '-c', " + repr(job) + "], capture_output=True, text=True)\n"
                "print('JOB_RC=' + str(r.returncode))\n"
                "print(r.stdout)\n"
                "print(r.stderr)\n"
            )
            result = run(
                [str(script("forge-agent-sandbox")), "--agent", "--", "/usr/bin/python3", "-c", agent_code],
                env=env, timeout=40,
            )
            out = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, out)
            self.assertIn("JOB_RC=0", result.stdout, out)
            self.assertIn("JOB_START", result.stdout, out)
            self.assertIn("JOB_DONE", result.stdout, out)
            self.assertIn("WS_WRITE_OK", result.stdout, out)
            self.assertIn("size=1024k", result.stdout, out)
            self.assertIn("size=262144k", result.stdout, out)
            self.assertIn("size=2048k", result.stdout, out)
            self.assertIn("No space left on device", result.stdout, out)
            self.assertIn("BIG_RC=1", result.stdout, out)
            self.assertIn("Read-only file system", result.stdout, out)
            self.assertNotIn("BIG_RC=0", result.stdout)
            self.assertNotIn("DEV_RC=0", result.stdout)

    def test_sandbox_refuses_to_start_on_battery(self):
        with tmpdir() as td:
            base = Path(td)
            bat = base / "power"
            (bat / "BAT0").mkdir(parents=True)
            (bat / "BAT0" / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "AC").mkdir()
            (bat / "AC" / "type").write_text("Mains\n", encoding="utf-8")
            (bat / "AC" / "online").write_text("0\n", encoding="utf-8")
            result = run([str(script("forge-agent-sandbox")), "--", "/bin/true"], env={"FORGE_BATTERY_ROOT": str(bat), "FORGE_BWRAP_BIN": "/bin/true"})
            self.assertEqual(result.returncode, 3)
            self.assertIn("battery", result.stderr)

    def test_agent_egress_rules_allow_only_named_addresses_and_ports_for_agent_uid(self):
        with tmpdir() as td:
            base = Path(td)
            allow = base / "allowlist.txt"
            allow.write_text("# forge\nforge.test 8222\nexample.com 443\n", encoding="utf-8")
            resolve = base / "resolve.txt"
            resolve.write_text("forge.test 203.0.113.10\nexample.com 203.0.113.20 2001:db8::20\n", encoding="utf-8")
            dns = base / "resolv.conf"
            dns.write_text("nameserver 203.0.113.53\n", encoding="utf-8")
            env = {"FORGE_AGENT_NET_RESOLVE_FILE": str(resolve), "FORGE_AGENT_DNS_FILE": str(dns)}
            result = run([str(script("forge-agent-net")), "--allowlist", str(allow), "--uid", "390"], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            rules = result.stdout
            self.assertIn("table inet forge_agent", rules)
            self.assertIn("set allowed_v4_8222", rules)
            self.assertIn("203.0.113.10", rules)
            self.assertIn("set allowed_v4_443", rules)
            self.assertIn("set allowed_v6_443", rules)
            self.assertIn("203.0.113.20", rules)
            self.assertIn("2001:db8::20", rules)
            self.assertIn("meta skuid 390 ip daddr @allowed_v4_8222 tcp dport 8222 accept", rules)
            self.assertIn("meta skuid 390 ip daddr @allowed_v4_8222 udp dport 8222 accept", rules)
            self.assertIn("meta skuid 390 ip daddr @allowed_v4_443 tcp dport 443 accept", rules)
            self.assertIn("meta skuid 390 ip daddr @allowed_v4_443 udp dport 443 accept", rules)
            self.assertIn("meta skuid 390 ip6 daddr @allowed_v6_443 tcp dport 443 accept", rules)
            self.assertIn("meta skuid 390 ip6 daddr @allowed_v6_443 udp dport 443 accept", rules)
            self.assertIn("set dns_v4", rules)
            self.assertIn("203.0.113.53", rules)
            self.assertIn("meta skuid 390 ip daddr @dns_v4 udp dport 53 accept", rules)
            self.assertNotIn('oifname "lo" accept', rules)
            self.assertNotIn("ip daddr @allowed_v4 accept", rules)
            self.assertNotIn("meta skuid 390 udp dport 53 accept", rules)
            self.assertIn("meta skuid 390 drop", rules)
            self.assertIn("meta skuid != 390 accept", rules)
            # Inbound isolation is the job's own network namespace, never a uid input rule
            # (a new incoming packet has no local socket uid to match at the input hook).
            self.assertNotIn("chain input {", rules)
            self.assertNotIn("hook input", rules)
            self.assertEqual(rules.count("meta skuid 390 drop"), 1)
            self.assertEqual(rules.count("meta skuid != 390 accept"), 1)
            output_block = rules.split("chain output {", 1)[1]
            self.assertIn("meta skuid 390 ip daddr @allowed_v4_8222 tcp dport 8222 accept", output_block)
            self.assertIn("meta skuid 390 ip daddr @allowed_v4_8222 udp dport 8222 accept", output_block)
            self.assertIn("meta skuid 390 drop", output_block)
            # unknown host fails closed instead of emitting a weak allowlist
            allow.write_text("unknown.invalid\n", encoding="utf-8")
            bad = run([str(script("forge-agent-net")), "--allowlist", str(allow), "--uid", "390"], env=env)
            self.assertEqual(bad.returncode, 3)
            self.assertIn("cannot resolve", bad.stderr)
            # missing DNS resolver information also fails closed.
            allow.write_text("forge.test 8222\n", encoding="utf-8")
            dns.write_text("# no nameserver\n", encoding="utf-8")
            no_dns = run([str(script("forge-agent-net")), "--allowlist", str(allow), "--uid", "390"], env=env)
            self.assertEqual(no_dns.returncode, 3)
            self.assertIn("DNS resolver", no_dns.stderr)

    def test_setup_and_job_refuse_without_network_proxy_and_name_the_package(self):
        with tmpdir() as td:
            base = Path(td)
            empty_bin = base / "empty-bin"
            empty_bin.mkdir()
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            (base / "resolve").write_text("forge.test 203.0.113.10\n", encoding="utf-8")
            args = [sys.executable, str(script("forge-root-setup")), "--root", str(root), "--host", "t480s",
                    "--operator", "operator", "--forge-origin", "https://forge.test",
                    "--woodpecker-origin", "https://ci.test", "--grpc-host", "forge.test",
                    "--forge-admin", "admin-test", "--apply"]
            before = tree_snapshot(root)
            refused = run(args, env={"PATH": str(empty_bin), "FORGE_AGENT_NET_RESOLVE_FILE": str(base / "resolve")})
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("slirp4netns", refused.stderr)
            self.assertIn("package slirp4netns", refused.stderr)
            self.assertNotIn("pasta", refused.stderr.lower())
            self.assertNotIn("passt", refused.stderr.lower())
            self.assertEqual(tree_snapshot(root), before)
            # The runtime job shell also refuses instead of running a job in the host network.
            workspace = base / "workspace"
            workspace.mkdir()
            helper = job_shell_with_config(base / "job-helper", workspace=str(workspace), slirp=str(empty_bin / "slirp4netns"))
            job_env = {
                "PATH": str(empty_bin),
                "FORGE_AGENT_WORKSPACE": str(workspace),
                "FORGE_JOB_REAL_SH": "/bin/sh",
                "FORGE_JOB_REAL_BASH": "/bin/bash",
                "FORGE_BATTERY_ROOT": str(base / "no-battery"),
            }
            refused_job = run([sys.executable, str(helper), "--", "/bin/true"], env=job_env)
            self.assertEqual(refused_job.returncode, 3, refused_job.stdout + refused_job.stderr)
            self.assertIn("slirp4netns", refused_job.stderr)
            self.assertIn("package slirp4netns", refused_job.stderr)
            self.assertNotIn("pasta", refused_job.stderr.lower())
            self.assertNotIn("passt", refused_job.stderr.lower())

    def test_pasta_is_gone_and_slirp4netns_is_the_only_job_network(self):
        with tmpdir() as td:
            base = Path(td)
            fake_bin = base / "fake-bin"
            fake_bin.mkdir()
            marker = base / "pasta-was-run"
            fake_pasta = fake_bin / "pasta"
            fake_pasta.write_text("#!/bin/sh\necho ran > '" + str(marker) + "'\nexit 0\n", encoding="utf-8")
            fake_pasta.chmod(0o755)
            # Setup on the agent must ask only for slirp4netns and name its package.
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            (base / "resolve").write_text("forge.test 203.0.113.10\n", encoding="utf-8")
            before = tree_snapshot(root)
            refused = run(
                [sys.executable, str(script("forge-root-setup")), "--root", str(root), "--host", "t480s",
                 "--operator", "operator", "--forge-origin", "https://forge.test",
                 "--woodpecker-origin", "https://ci.test", "--grpc-host", "forge.test",
                 "--forge-admin", "admin-test", "--apply"],
                env={"PATH": str(fake_bin), "FORGE_AGENT_NET_RESOLVE_FILE": str(base / "resolve")},
            )
            self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
            self.assertIn("slirp4netns", refused.stderr)
            self.assertIn("package slirp4netns", refused.stderr)
            self.assertNotIn("pasta", refused.stderr.lower())
            self.assertNotIn("passt", refused.stderr.lower())
            self.assertEqual(tree_snapshot(root), before)
            # The job shell never falls back to pasta, even when only pasta is present.
            workspace = base / "workspace"
            workspace.mkdir()
            helper = job_shell_with_config(base / "job-helper", workspace=str(workspace), slirp=str(fake_bin / "slirp4netns"))
            job_env = {
                "PATH": str(fake_bin),
                "FORGE_AGENT_WORKSPACE": str(workspace),
                "FORGE_JOB_REAL_SH": "/bin/sh",
                "FORGE_JOB_REAL_BASH": "/bin/bash",
                "FORGE_BATTERY_ROOT": str(base / "no-battery"),
            }
            refused_job = run([sys.executable, str(helper), "--", "/bin/true"], env=job_env)
            self.assertEqual(refused_job.returncode, 3, refused_job.stdout + refused_job.stderr)
            self.assertIn("slirp4netns", refused_job.stderr)
            self.assertIn("package slirp4netns", refused_job.stderr)
            self.assertNotIn("pasta", refused_job.stderr.lower())
            self.assertNotIn("passt", refused_job.stderr.lower())
            self.assertFalse(marker.exists(), "pasta was executed as a job-network fallback")
            # No script, source recipe or operator page offers pasta or passt anymore.
            for path in list((ROOT / "all/.local/bin").glob("forge*")) + list(ROOT.glob("services-forge*.org")) + [ROOT / "docs/forge-setup.md"]:
                if path.is_file():
                    text = path.read_text(encoding="utf-8").lower()
                    self.assertNotIn("pasta", text, path.name)
                    self.assertNotIn("passt", text, path.name)

    def _host_ipv4(self) -> str:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("203.0.113.1", 9))
            return sock.getsockname()[0]
        finally:
            sock.close()

    def test_job_network_namespace_real_packets_isolates_inbound_and_reaches_named_host(self):
        with tmpdir() as td:
            base = Path(td)
            host_ip = self._host_ipv4()
            probe4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe4.bind((host_ip, 0)); p4 = probe4.getsockname()[1]; probe4.close()
            probe6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            probe6.bind(("::1", 0)); p6 = probe6.getsockname()[1]; probe6.close()
            probeu = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probeu.bind((host_ip, 0)); pu = probeu.getsockname()[1]; probeu.close()
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_BATTERY_ROOT": str(base / "no-battery"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            listener = (
                "import socket, sys, time\n"
                "p4,p6,pu = map(int, sys.argv[1:4])\n"
                "s4 = socket.socket(); s4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s4.bind(('0.0.0.0', p4)); s4.listen(5); s4.settimeout(0.1)\n"
                "s6 = socket.socket(socket.AF_INET6); s6.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1); s6.bind(('::', p6)); s6.listen(5); s6.settimeout(0.1)\n"
                "u4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); u4.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); u4.bind(('0.0.0.0', pu)); u4.settimeout(0.1)\n"
                "print('READY', flush=True)\n"
                "sys.stdin.readline()\n"
                "s4.close(); s6.close(); u4.close()\n"
                "print('DONE', flush=True)\n"
            )
            job_a = subprocess.Popen(
                [str(script("forge-agent-sandbox")), "--", "/usr/bin/python3", "-c", listener, str(p4), str(p6), str(pu)],
                env=dict(os.environ, **env), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                ready, _, _ = select.select([job_a.stdout], [], [], 20)
                self.assertTrue(ready, "job A did not become ready")
                line = job_a.stdout.readline().strip()
                self.assertEqual(line, "READY", job_a.stderr.read() if line != "READY" else line)
                # Host side real packets: no new inbound path reaches a job listener on IPv4, IPv6 or UDP.
                for family, addr, port in ((socket.AF_INET, "127.0.0.1", p4), (socket.AF_INET, host_ip, p4), (socket.AF_INET6, "::1", p6)):
                    sock = socket.socket(family, socket.SOCK_STREAM)
                    sock.settimeout(0.6)
                    try:
                        sock.connect((addr, port))
                    except OSError:
                        pass
                    else:
                        self.fail(f"host reached job listener {addr}:{port}")
                    finally:
                        sock.close()
                for addr in ("127.0.0.1", host_ip):
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.settimeout(0.4)
                    try:
                        sock.sendto(b"PING", (addr, pu))
                        data, _ = sock.recvfrom(100)
                        self.fail(f"host reached job UDP listener {addr}:{pu}: {data!r}")
                    except OSError:
                        pass
                    finally:
                        sock.close()
                # A second job in its own namespace cannot reach the first job's listeners either.
                second = (
                    "import socket, sys\n"
                    "p4,p6,pu = map(int, sys.argv[1:4]); host = sys.argv[4]\n"
                    "failed = 0\n"
                    "for fam, addr, port in ((socket.AF_INET, '127.0.0.1', p4), (socket.AF_INET, host, p4), (socket.AF_INET6, '::1', p6)):\n"
                    "    s = socket.socket(fam, socket.SOCK_STREAM); s.settimeout(0.5)\n"
                    "    try: s.connect((addr, port)); print('SECOND_CONNECTED', addr, port, flush=True)\n"
                    "    except OSError: failed += 1\n"
                    "    finally: s.close()\n"
                    "for addr in ('127.0.0.1', host):\n"
                    "    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(0.3)\n"
                    "    try: s.sendto(b'PING', (addr, pu)); d,_ = s.recvfrom(100); print('SECOND_UDP_GOT', addr, d, flush=True)\n"
                    "    except OSError: failed += 1\n"
                    "    finally: s.close()\n"
                    "print('SECOND_FAILED', failed, flush=True)\n"
                )
                job_b = run(
                    [str(script("forge-agent-sandbox")), "--", "/usr/bin/python3", "-c", second, str(p4), str(p6), str(pu), host_ip],
                    env=env, timeout=30,
                )
                out_b = job_b.stdout + job_b.stderr
                self.assertEqual(job_b.returncode, 0, out_b)
                self.assertIn("SECOND_FAILED 5", out_b)
                self.assertNotIn("SECOND_CONNECTED", out_b)
                self.assertNotIn("SECOND_UDP_GOT", out_b)
                # A named host (a listener on the host's LAN/tailnet address) is reachable outwards.
                host_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                host_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                host_server.bind((host_ip, 0))
                host_server.listen(2)
                host_port = host_server.getsockname()[1]
                received = []
                def serve_once():
                    host_server.settimeout(8)
                    try:
                        conn, _ = host_server.accept()
                        conn.sendall(b"NAMED_OK")
                        conn.close()
                    except OSError:
                        pass
                thread = threading.Thread(target=serve_once, daemon=True)
                thread.start()
                client = (
                    "import socket, sys\n"
                    "s = socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3)\n"
                    "print('NAMED_REPLY=' + s.recv(20).decode(), flush=True); s.close()\n"
                )
                job_c = run(
                    [str(script("forge-agent-sandbox")), "--", "/usr/bin/python3", "-c", client, host_ip, str(host_port)],
                    env=env, timeout=30,
                )
                self.assertEqual(job_c.returncode, 0, job_c.stdout + job_c.stderr)
                self.assertIn("NAMED_REPLY=NAMED_OK", job_c.stdout)
                thread.join(timeout=3)
                host_server.close()
            finally:
                if job_a.poll() is None:
                    try:
                        job_a.stdin.write("\n"); job_a.stdin.flush()
                    except OSError:
                        pass
                try:
                    out_a, err_a = job_a.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    job_a.kill()
                    out_a, err_a = job_a.communicate()
                self.assertEqual(job_a.returncode, 0, (out_a or "") + (err_a or ""))

    def test_agent_egress_real_nft_allows_only_named_udp_tcp_and_configured_dns(self):
        with tmpdir() as td:
            base = Path(td)
            script_text = r'''
import os, sys, subprocess, socket, threading, time, json, select, atexit
repo, work = sys.argv[1], sys.argv[2]
os.makedirs(work, exist_ok=True)
children = []
def cleanup():
    for item in reversed(children):
        try:
            if item.poll() is None:
                if item.stdin is not None:
                    try:
                        item.stdin.write("\n"); item.stdin.flush()
                    except Exception:
                        pass
                item.terminate()
                try: item.wait(timeout=3)
                except Exception:
                    item.kill(); item.wait()
        except Exception:
            pass
atexit.register(cleanup)
def sh(cmd, **kw):
    return subprocess.run(cmd, text=True, capture_output=True, timeout=10, **kw)
# Two network namespaces: A (server, no nft rules) behind a veth from B (proxy/job side).
subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
subprocess.run(["ip", "link", "add", "v0", "type", "veth", "peer", "name", "v1"], check=True)
a_proc = subprocess.Popen(["unshare", "-n", "sleep", "60"])
children.append(a_proc)
time.sleep(0.2)
subprocess.run(["ip", "link", "set", "v1", "netns", str(a_proc.pid)], check=True)
subprocess.run(["ip", "addr", "add", "203.0.113.2/24", "dev", "v0"], check=True)
subprocess.run(["ip", "link", "set", "v0", "up"], check=True)
for cmd in (
    ["ip", "link", "set", "lo", "up"],
    ["ip", "addr", "add", "203.0.113.1/24", "dev", "v1"],
    ["ip", "addr", "add", "203.0.113.3/24", "dev", "v1"],
    ["ip", "link", "set", "v1", "up"],
):
    r = sh(["nsenter", "-t", str(a_proc.pid), "-n"] + cmd)
    if r.returncode != 0:
        raise SystemExit("nsenter setup failed: " + r.stderr)
server_src = r"""
import socket, threading, sys, time, os
stop = threading.Event()
sockets = []
def tcp_listener(host, port, label):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((host, port)); s.listen(5); s.settimeout(0.2); sockets.append(s)
    def loop():
        while not stop.is_set():
            try: c,_ = s.accept(); c.sendall(label); c.close()
            except socket.timeout: pass
            except OSError: break
    t = threading.Thread(target=loop, daemon=True); t.start()
def udp_listener(host, port, label):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((host, port)); s.settimeout(0.2); sockets.append(s)
    def loop():
        while not stop.is_set():
            try:
                d,a = s.recvfrom(1024); s.sendto(label, a)
            except socket.timeout: pass
            except OSError: break
    t = threading.Thread(target=loop, daemon=True); t.start()
tcp_listener("203.0.113.1", 18080, b"TCP_ALLOWED_OK")
udp_listener("203.0.113.1", 18080, b"UDP_ALLOWED_OK")
tcp_listener("203.0.113.1", 18081, b"TCP_DENIED_LEAK")
udp_listener("203.0.113.1", 18081, b"UDP_DENIED_LEAK")
udp_listener("203.0.113.3", 53, b"DNS_CONFIGURED_OK")
udp_listener("203.0.113.1", 53, b"DNS_OTHER_LEAK")
open(sys.argv[1], "w").write("ready\n")
sys.stdin.readline()
stop.set(); time.sleep(0.3)
for s in sockets: s.close()
print("SERVER_DONE", flush=True)
"""
server_path = os.path.join(work, "server.py")
open(server_path, "w").write(server_src)
ready = os.path.join(work, "server.ready")
server = subprocess.Popen(["nsenter", "-t", str(a_proc.pid), "-n", sys.executable, server_path, ready],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
children.append(server)
deadline = time.time() + 5
while time.time() < deadline and not os.path.exists(ready):
    if server.poll() is not None:
        raise SystemExit("server failed: " + server.stderr.read())
    time.sleep(0.05)
if not os.path.exists(ready):
    raise SystemExit("server did not become ready")
allow = os.path.join(work, "allow.txt")
resolve = os.path.join(work, "resolve.txt")
open(allow, "w").write("allowed.test 18080\n")
open(resolve, "w").write("allowed.test 203.0.113.1\n")
rules_path = os.path.join(work, "rules.nft")
env = dict(os.environ, FORGE_AGENT_NET_RESOLVE_FILE=resolve)
r = subprocess.run([sys.executable, os.path.join(repo, "all/.local/bin/forge-agent-net"),
                    "--allowlist", allow, "--uid", str(os.getuid()), "--dns", "203.0.113.3",
                    "--output", rules_path], env=env, text=True, capture_output=True, timeout=10)
if r.returncode != 0:
    raise SystemExit("render failed: " + r.stderr)
rules_text = open(rules_path).read()
if "chain input" in rules_text or "hook input" in rules_text:
    raise SystemExit("input chain must not be present")
r = sh(["/sbin/nft", "-f", rules_path])
if r.returncode != 0:
    raise SystemExit("nft load failed: " + r.stderr)
client_src = r"""
import socket, sys
host, dns_ok, dns_bad = sys.argv[1], sys.argv[2], sys.argv[3]
def tcp(port, label):
    s = socket.socket(); s.settimeout(1.5)
    try:
        s.connect((host, port)); s.sendall(b"x"); d = s.recv(64); s.close()
        print(label, "CONNECTED", d.decode(), flush=True)
    except OSError as e:
        print(label, "BLOCKED", flush=True)
def udp(port, label, addr=None):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(1.0)
    try:
        s.sendto(b"x", (addr or host, port)); d,_ = s.recvfrom(128)
        print(label, "GOT", d.decode(), flush=True)
    except OSError:
        print(label, "BLOCKED", flush=True)
tcp(18080, "TCP_ALLOWED")
udp(18080, "UDP_ALLOWED")
tcp(18081, "TCP_DENIED")
udp(18081, "UDP_DENIED")
udp(53, "DNS_CONFIGURED", dns_ok)
udp(53, "DNS_OTHER", dns_bad)
"""
ws = os.path.join(work, "ws"); os.makedirs(ws, exist_ok=True)
client_path = os.path.join(ws, "client.py")
open(client_path, "w").write(client_src)
job_helper = os.path.join(work, "forge-job-shell")
import shutil
shutil.copy2(os.path.join(repo, "all/.local/bin/forge-job-shell"), job_helper)
open(os.path.join(work, "forge-job-shell.conf"), "w").write(
    "bwrap=/usr/bin/bwrap\n"
    "slirp=/usr/bin/slirp4netns\n"
    "real_sh=/bin/sh\n"
    "real_bash=/bin/bash\n"
    "sysroot=\n"
    f"workspace={ws}\n"
    "root_bytes=67108864\n"
    "build_lock=\n"
)
job_env = dict(os.environ)
job_env.update({
    "FORGE_AGENT_WORKSPACE": ws,
    "FORGE_JOB_ROOT_BYTES": "67108864",
    "FORGE_JOB_REAL_SH": "/bin/sh",
    "FORGE_JOB_REAL_BASH": "/bin/bash",
    "PATH": "/usr/local/lib/forge-setup/bin:/usr/local/bin:/usr/bin:/bin",
})
job = subprocess.run([sys.executable, job_helper,
                      "--", sys.executable, client_path, "203.0.113.1", "203.0.113.3", "203.0.113.1"],
                     env=job_env, text=True, capture_output=True, timeout=30)
print(job.stdout)
if job.stderr.strip():
    print("JOB_ERR:", job.stderr, file=sys.stderr)
for expected in ("TCP_ALLOWED CONNECTED TCP_ALLOWED_OK", "UDP_ALLOWED GOT UDP_ALLOWED_OK",
                 "TCP_DENIED BLOCKED", "UDP_DENIED BLOCKED",
                 "DNS_CONFIGURED GOT DNS_CONFIGURED_OK", "DNS_OTHER BLOCKED"):
    if expected not in job.stdout:
        print("MISSING:", expected, file=sys.stderr)
        server.stdin.write("\n"); server.stdin.flush(); server.wait(timeout=5); a_proc.terminate()
        raise SystemExit(1)
server.stdin.write("\n"); server.stdin.flush()
server.wait(timeout=8)
a_proc.terminate(); a_proc.wait(timeout=5)
print("REAL_NET_TEST_OK")
'''
            helper = base / "real_net.py"
            helper.write_text(script_text, encoding="utf-8")
            result = run(["unshare", "-Urn", sys.executable, str(helper), str(ROOT), str(base / "work")], timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("REAL_NET_TEST_OK", result.stdout)
            self.assertIn("TCP_ALLOWED CONNECTED TCP_ALLOWED_OK", result.stdout)
            self.assertIn("UDP_ALLOWED GOT UDP_ALLOWED_OK", result.stdout)
            self.assertIn("TCP_DENIED BLOCKED", result.stdout)
            self.assertIn("UDP_DENIED BLOCKED", result.stdout)
            self.assertIn("DNS_CONFIGURED GOT DNS_CONFIGURED_OK", result.stdout)
            self.assertIn("DNS_OTHER BLOCKED", result.stdout)

    def test_root_setup_installs_agent_allowlist_and_egress_rules(self):
        with tmpdir() as td:
            base = Path(td)
            root, home = RootSetupTests.make_root(RootSetupTests(), base)
            resolve = base / "resolve.txt"
            hosts = ("forge.test", "codeberg.org", "github.com", "crates.io", "static.crates.io", "index.crates.io", "registry.npmjs.org", "nodejs.org", "proxy.golang.org", "sum.golang.org", "deb.debian.org", "security.debian.org")
            resolve.write_text("\n".join(f"{h} 203.0.113.{i + 1}" for i, h in enumerate(hosts)) + "\n", encoding="utf-8")
            args = RootSetupTests.base_args(RootSetupTests(), root, home, "t480s")
            result = run(args + ["--apply"], env={"FORGE_AGENT_NET_RESOLVE_FILE": str(resolve)})
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            allow = (root / "etc/forge/agent-allowlist.txt").read_text(encoding="utf-8")
            self.assertIn("forge.test", allow)
            self.assertIn("crates.io", allow)
            egress = (root / "etc/forge/agent-egress.nft").read_text(encoding="utf-8")
            self.assertIn("203.0.113.1", egress)
            self.assertIn("meta skuid", egress)
            self.assertIn("drop", egress)
            self.assertTrue((root / "usr/local/lib/forge-setup/bin/forge-agent-sandbox").is_file())
            self.assertTrue((root / "usr/local/lib/forge-setup/bin/forge-battery-check").is_file())
            self.assertTrue((root / "usr/local/lib/forge-setup/bin/forge-play-check").is_file())
            self.assertTrue((root / "usr/local/lib/forge-setup/bin/forge-agent-net").is_file())
            play_conf = (root / "etc/forge/play.conf").read_text(encoding="utf-8")
            self.assertIn("enabled=1", play_conf)
            self.assertIn("wait_seconds=120", play_conf)
            self.assertIn("retroarch", play_conf)
            self.assertIn("dosbox", play_conf)
            self.assertIn("browser_profile_dirs=", play_conf)
            self.assertIn("wineserver", play_conf)
            self.assertEqual((root / "etc/forge/play.conf").stat().st_mode & 0o777, 0o644)


class JobEntryTests(unittest.TestCase):
    HELPER_BODY = (
        "import hashlib, json, os, sys\n"
        "from pathlib import Path\n"
        "raw = [x for x in Path('/proc/self/environ').read_bytes().split(b'\\0') if x]\n"
        "def digest(items):\n"
        "    h = hashlib.sha256()\n"
        "    for b in items:\n"
        "        h.update(len(b).to_bytes(8, 'little')); h.update(b)\n"
        "    return h.hexdigest()\n"
        "argv = [x.encode('utf-8', 'surrogateescape') for x in sys.argv[1:]]\n"
        "print(json.dumps({'argv': [x.decode('utf-8', 'surrogateescape') for x in argv] if len(argv) < 200 else None, "
        "'argc': len(argv), 'argv_sha': digest(argv), 'arg_max': max(map(len, argv), default=0), "
        "'env': [x.decode('utf-8', 'surrogateescape') for x in raw] if len(raw) < 200 else None, "
        "'env_count': len(raw), 'env_sha': digest(raw)}))\n"
    )
    LAUNCHER_BODY = (
        "import base64, ctypes, json, sys\n"
        "p = json.load(open(sys.argv[1]))\n"
        "argv = [base64.b64decode(x) for x in p['argv']]\n"
        "envp = [base64.b64decode(x) for x in p['envp']]\n"
        "A = ctypes.c_char_p * (len(argv) + 1)\n"
        "E = ctypes.c_char_p * (len(envp) + 1)\n"
        "a = A(*argv, None)\n"
        "e = E(*envp, None)\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "libc.execve.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]\n"
        "libc.execve(sys.argv[2].encode(), a, e)\n"
        "sys.stderr.write('launcher execve failed: %d\\n' % ctypes.get_errno())\n"
        "sys.exit(111)\n"
    )
    PROTECT_BODY = (
        "import hashlib, os\n"
        "from pathlib import Path\n"
        "target = Path(TARGET)\n"
        "before = target.read_bytes()\n"
        "mode = target.stat().st_mode & 0o777\n"
        "attempts = []\n"
        "def attempt(name, fn):\n"
        "    try:\n"
        "        fn()\n"
        "    except OSError as exc:\n"
        "        attempts.append((name, exc.errno))\n"
        "    else:\n"
        "        raise AssertionError(name + ' succeeded on ' + str(target))\n"
        "attempt('open_wb', lambda: open(target, 'wb').write(b'ATTACK'))\n"
        "attempt('open_rb_plus', lambda: open(target, 'r+b').write(b'ATTACK'))\n"
        "attempt('truncate', lambda: os.truncate(target, 0))\n"
        "attempt('chmod', lambda: os.chmod(target, 0o777))\n"
        "attempt('unlink', lambda: os.unlink(target))\n"
        "attempt('rename', lambda: os.rename(target, str(target) + '.moved'))\n"
        "tmp = target.parent / 'replace.tmp'\n"
        "try:\n"
        "    tmp.write_bytes(b'REPLACEMENT')\n"
        "except OSError:\n"
        "    pass\n"
        "else:\n"
        "    attempt('replace', lambda: os.replace(tmp, target))\n"
        "after = target.read_bytes()\n"
        "if after != before:\n"
        "    raise AssertionError('target bytes changed')\n"
        "if (target.stat().st_mode & 0o777) != mode:\n"
        "    raise AssertionError('target mode changed')\n"
        "print('PROTECTED=' + str(target) + ' attempts=' + str(len(attempts)) + ' sha=' + hashlib.sha256(after).hexdigest() + ' mode=' + oct(mode))\n"
    )

    def digest(self, items: list[bytes]) -> str:
        h = hashlib.sha256()
        for b in items:
            h.update(len(b).to_bytes(8, "little"))
            h.update(b)
        return h.hexdigest()

    def sandbox_module(self):
        loader = importlib.machinery.SourceFileLoader("forge_agent_sandbox_entry_test", str(script("forge-agent-sandbox")))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def embedded_entry(self) -> tuple[bytes, str]:
        mod = self.sandbox_module()
        return base64.b64decode(mod.ENTRY_B64, validate=True), mod.ENTRY_SHA256

    def invoke_entry(self, argv: list[bytes], envp: list[bytes]):
        with tmpdir() as td:
            base = Path(td)
            helper = base / "helper.py"
            helper.write_text(self.HELPER_BODY, encoding="utf-8")
            entry = base / "entry"
            entry.write_bytes(self.embedded_entry()[0])
            entry.chmod(0o755)
            launcher = base / "launcher.py"
            launcher.write_text(self.LAUNCHER_BODY, encoding="utf-8")
            payload = base / "payload.json"
            payload.write_text(json.dumps({
                "argv": [base64.b64encode(x).decode("ascii") for x in argv],
                "envp": [base64.b64encode(x).decode("ascii") for x in envp],
            }), encoding="utf-8")
            cmd = [
                "bwrap", "--unshare-user", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
                "--tmpfs", "/run", "--dir", "/run/forge-job",
                "--ro-bind", str(helper), "/run/forge-job/helper.py", "--clearenv",
                "--", "/usr/bin/python3", "-I", str(launcher), str(payload), str(entry),
            ]
            return run(cmd, timeout=30)

    def run_entry(self, argv: list[bytes], envp: list[bytes]) -> dict:
        result = self.invoke_entry(argv, envp)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def assert_entry_refused(self, result, code: int, message: str):
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, message)

    def test_job_entry_source_builds_exact_embedded_bytes_and_skips_without_compiler(self):
        source = ROOT / "all/.local/share/dotcortex/forge/forge-job-entry.c"
        self.assertTrue(source.is_file(), "tangled forge-job-entry.c is missing")
        embedded, expected_sha = self.embedded_entry()
        self.assertEqual(hashlib.sha256(embedded).hexdigest(), expected_sha)
        build_command = "gcc -Os -ffreestanding -fno-stack-protector -fno-asynchronous-unwind-tables -fno-pie -no-pie -static -nostdlib -s -Wl,--build-id=none -Wl,-z,noseparate-code -Wl,-z,noexecstack"
        self.assertIn(build_command + " -o /tmp/forge-job-entry all/.local/share/dotcortex/forge/forge-job-entry.c",
                      (ROOT / "services-forge.org").read_text(encoding="utf-8"))
        if shutil.which("gcc") is None:
            self.skipTest("gcc is not installed: cannot build forge-job-entry.c from source")
        with tmpdir() as td:
            out = Path(td) / "forge-job-entry"
            cmd = build_command.split() + ["-o", str(out), str(source)]
            built = run(cmd, timeout=60)
            self.assertEqual(built.returncode, 0, built.stderr)
            self.assertEqual(out.read_bytes(), embedded, "source build differs from embedded ENTRY_B64")

    def test_job_entry_has_no_writable_executable_segment(self):
        data, _ = self.embedded_entry()
        self.assertEqual(data[:4], b"\x7fELF")
        self.assertEqual((data[4], data[5]), (2, 1))
        self.assertEqual(struct.unpack_from("<H", data, 18)[0], 62)
        phoff = struct.unpack_from("<Q", data, 32)[0]
        phentsize = struct.unpack_from("<H", data, 54)[0]
        phnum = struct.unpack_from("<H", data, 56)[0]
        loads, stacks = [], []
        for i in range(phnum):
            off = phoff + i * phentsize
            p_type, p_flags = struct.unpack_from("<II", data, off)
            if p_type == 1:
                loads.append(p_flags)
            elif p_type == 0x6474E551:
                stacks.append(p_flags)
        self.assertTrue(any(f & 1 and not f & 2 for f in loads), "no read-execute LOAD segment")
        self.assertTrue(any(f & 2 and not f & 1 for f in loads), "no write-only LOAD segment")
        for flags in loads:
            self.assertFalse((flags & 1) and (flags & 2), "LOAD segment is both writable and executable")
        for flags in stacks:
            self.assertFalse(flags & 1, "GNU_STACK is executable")

    def test_job_entry_strips_loader_variables_and_keeps_near_names(self):
        stripped = [
            b"LD_PRELOAD=/tmp/x.so", b"LD_LIBRARY_PATH=/tmp", b"LD_AUDIT=/tmp/a.so", b"LD_DEBUG=all",
            b"GLIBC_TUNABLES=glibc.malloc.check=1", b"GCONV_PATH=/tmp/gconv", b"BASH_ENV=/tmp/env.sh",
            b"ENV=/tmp/env.sh", b"__forge_job_invoked=evil",
        ]
        kept = [
            b"LDX=keep", b"LDFLAGS=-L/tmp", b"GLIBC_TUNABLES_EXTRA=keep", b"GCONV_PATHX=keep",
            b"BASH_ENVIRONMENT=keep", b"BASH_ENV_EXTRA=keep", b"ENVIRONMENT=keep", b"ENV_EXTRA=keep",
            b"__forge_job_invoked_extra=keep", b"ORDINARY=value", b"EMPTY=",
        ]
        envp = []
        for i in range(max(len(stripped), len(kept))):
            if i < len(kept):
                envp.append(kept[i])
            if i < len(stripped):
                envp.append(stripped[i])
        result = self.run_entry([b"/bin/sh", b"-c", b"echo hi"], envp)
        self.assertEqual(result["env"], [x.decode() for x in kept])
        self.assertEqual(result["env_sha"], self.digest(kept))
        self.assertEqual(result["argv"], ["__forge_job_invoked=sh", "-c", "echo hi"])

    def test_job_entry_handles_empty_environment(self):
        result = self.run_entry([b"/bin/sh", b"-c", b"echo EMPTY_OK"], [])
        self.assertEqual(result["env"], [])
        self.assertEqual(result["env_count"], 0)
        self.assertEqual(result["argv"], ["__forge_job_invoked=sh", "-c", "echo EMPTY_OK"])

    def test_job_entry_handles_very_large_environment(self):
        kept, envp = [], []
        for i in range(700):
            entry = f"BIG_{i:04d}=".encode("ascii") + (f"{i:04d}".encode("ascii") * 375)
            if i % 14 == 0:
                envp.append(f"LD_BIG_{i:04d}=bad".encode("ascii"))
            kept.append(entry)
            envp.append(entry)
        result = self.run_entry([b"/bin/sh"], envp)
        self.assertEqual(result["env_count"], len(kept))
        self.assertEqual(result["env_sha"], self.digest(kept))

    def test_job_entry_preserves_variable_without_equals(self):
        result = self.run_entry([b"/bin/sh"], [b"NO_EQUALS", b"ENV", b"GOOD=1"])
        self.assertEqual(result["env"], ["NO_EQUALS", "ENV", "GOOD=1"])

    def test_job_entry_passes_many_and_very_long_arguments_unchanged(self):
        argv = [b"/bin/sh"] + [f"arg-{i:04d}".encode("ascii") for i in range(1200)] + [b"L" * 100000]
        result = self.run_entry(argv, [b"KEEP=1"])
        expected = [b"__forge_job_invoked=sh"] + argv[1:]
        self.assertEqual(result["argc"], len(expected))
        self.assertEqual(result["argv_sha"], self.digest(expected))
        self.assertEqual(result["arg_max"], 100000)
        self.assertIsNone(result["argv"])

    def test_job_entry_refuses_too_many_arguments_at_limit_and_one_above(self):
        argv = [b"/bin/sh"] + [f"arg-{i:04d}".encode("ascii") for i in range(4091)]
        result = self.run_entry(argv, [b"KEEP=1"])
        expected = [b"__forge_job_invoked=sh"] + argv[1:]
        self.assertEqual(result["argc"], len(expected))
        self.assertEqual(result["argv_sha"], self.digest(expected))
        self.assertEqual(result["env"], ["KEEP=1"])
        too_many = [b"/bin/sh"] + [f"arg-{i:04d}".encode("ascii") for i in range(4092)]
        refused = self.invoke_entry(too_many, [b"KEEP=1"])
        self.assert_entry_refused(refused, 121, "forge-job-entry: too many arguments\n")

    def test_job_entry_refuses_too_many_variables_at_limit_and_one_above(self):
        envp = [f"K{i:04d}=v".encode("ascii") for i in range(4095)]
        result = self.run_entry([b"/bin/sh"], envp)
        self.assertEqual(result["env_count"], len(envp))
        self.assertEqual(result["env_sha"], self.digest(envp))
        self.assertIsNone(result["env"])
        refused = self.invoke_entry([b"/bin/sh"], envp + [b"OVER=v"])
        self.assert_entry_refused(refused, 122, "forge-job-entry: too many variables\n")

    def test_job_entry_refuses_too_long_shell_name_at_limit_and_one_above(self):
        at_limit = b"/" + b"n" * 399
        result = self.run_entry([at_limit, b"-c", b"true"], [b"KEEP=1"])
        expected_tag = "__forge_job_invoked=" + "n" * 399
        self.assertEqual(len(expected_tag), 419)
        self.assertEqual(result["argv"], [expected_tag, "-c", "true"])
        refused = self.invoke_entry([b"/" + b"n" * 400, b"-c", b"true"], [b"KEEP=1"])
        self.assert_entry_refused(refused, 123, "forge-job-entry: shell name too long\n")

    def test_job_entry_handles_empty_one_and_two_character_variables(self):
        result = self.run_entry([b"/bin/sh"], [b""])
        self.assertEqual(result["env_count"], 0)
        envp = [b"", b"L", b"LD", b"LD_", b"LD_X=1", b"=", b"A=1", b"AB=2", b"EMPTY="]
        kept = [b"L", b"LD", b"=", b"A=1", b"AB=2", b"EMPTY="]
        result = self.run_entry([b"/bin/sh", b"-c", b"true"], envp)
        self.assertEqual(result["env"], [x.decode("ascii") for x in kept])
        self.assertEqual(result["env_sha"], self.digest(kept))

    def test_job_entry_failed_exec_errors_and_never_falls_back_to_a_shell(self):
        with tmpdir() as td:
            base = Path(td)
            entry = base / "sh"
            entry.write_bytes(self.embedded_entry()[0])
            entry.chmod(0o755)
            real_python = os.path.realpath("/usr/bin/python3")
            cmd = [
                "bwrap", "--unshare-user", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
                "--ro-bind", "/dev/null", real_python, "--clearenv", "--",
                str(entry), "-c", "echo SHELL_FALLBACK",
            ]
            result = run(cmd, timeout=30)
            self.assertEqual(result.returncode, 127, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("SHELL_FALLBACK", result.stdout + result.stderr)
            self.assertEqual(result.stderr.strip(), "forge-job-entry: exec failed")

    def test_job_arguments_reach_the_job_unchanged(self):
        code = (
            "import hashlib, json, sys\n"
            "def digest(items):\n"
            "    h = hashlib.sha256()\n"
            "    for x in items:\n"
            "        b = x.encode('utf-8', 'surrogateescape'); h.update(len(b).to_bytes(8, 'little')); h.update(b)\n"
            "    return h.hexdigest()\n"
            "args = sys.argv[1:]\n"
            "print(json.dumps({'argc': len(args), 'sha': digest(args), 'first': args[0], 'last': args[-1], 'max': max(map(len, args))}))\n"
        )
        args = ["", "two words", "line1\nline2", "-c", "--", "trailing space", "semi;colon", "ümlaut", "x" * 100000] + [f"arg-{i}" for i in range(300)]
        with tmpdir() as td:
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_AGENT_JOB_TIMEOUT": "30m",
                "FORGE_BATTERY_ROOT": str(Path(td) / "no-battery"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            cmd = [str(script("forge-agent-sandbox")), "--", "/usr/bin/python3", "-I", "-c", code] + args
            result = None
            for _ in range(2):
                result = run(cmd, env=env, timeout=40)
                if result.returncode == 0 and "bwrap: loopback:" not in result.stdout + result.stderr:
                    break
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            summary = json.loads(result.stdout.strip().splitlines()[-1])
            expected_sha = self.digest([a.encode("utf-8") for a in args])
            self.assertEqual(summary["argc"], len(args))
            self.assertEqual(summary["sha"], expected_sha)
            self.assertEqual(summary["first"], args[0])
            self.assertEqual(summary["last"], args[-1])
            self.assertEqual(summary["max"], 100000)

    def test_agent_shell_step_arguments_reach_the_job_unchanged(self):
        args = ["", "a b", "line\nbreak", "--", "-c", "z"]
        shell_script = "exec /usr/bin/python3 -I -c 'import json,sys; print(json.dumps(sys.argv[1:]))' \"$@\""
        agent_code = (
            "import json, subprocess\n"
            f"args = {args!r}\n"
            f"script = {shell_script!r}\n"
            "r = subprocess.run(['/bin/sh', '-c', script, 'job0', *args], capture_output=True, text=True)\n"
            "print('RC=' + str(r.returncode))\n"
            "print(r.stdout.strip())\n"
        )
        with tmpdir() as td:
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_AGENT_JOB_TIMEOUT": "30m",
                "FORGE_BATTERY_ROOT": str(Path(td) / "no-battery"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            cmd = [str(script("forge-agent-sandbox")), "--agent", "--", "/usr/bin/python3", "-I", "-c", agent_code]
            result = None
            for _ in range(2):
                result = run(cmd, env=env, timeout=40)
                if result.returncode == 0 and "bwrap: loopback:" not in result.stdout + result.stderr:
                    break
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("RC=0", result.stdout)
            self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]), args)

    def test_sandbox_refuses_missing_wrong_entry_or_non_x86_64(self):
        def missing(mod):
            mod.ENTRY_B64 = ""

        def wrong(mod):
            data = bytearray(base64.b64decode(mod.ENTRY_B64, validate=True))
            data[-1] ^= 1
            mod.ENTRY_B64 = base64.b64encode(bytes(data)).decode("ascii")

        def non_x86_64(mod):
            mod.platform = types.SimpleNamespace(machine=lambda: "aarch64")

        cases = (
            ("missing", missing, "missing"),
            ("wrong", wrong, "not the expected one"),
            ("machine", non_x86_64, "x86_64 only"),
        )
        for label, mutate, needle in cases:
            with self.subTest(case=label):
                mod = self.sandbox_module()
                mutate(mod)
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    rc = mod.main([str(script("forge-agent-sandbox")), "--print", "--", "/bin/true"])
                self.assertEqual(rc, 2)
                line = stderr.getvalue().strip()
                self.assertEqual(line.count("\n"), 0, line)
                self.assertEqual(line.count("."), 1, line)
                self.assertIn(needle, line)

    def assert_outer_sandbox_path_is_protected(self, target: str):
        code = self.PROTECT_BODY.replace("TARGET", repr(target))
        with tmpdir() as td:
            env = {
                "FORGE_AGENT_WORKSPACE": "/var/lib/forge-agent/workspace",
                "FORGE_AGENT_JOB_TIMEOUT": "30m",
                "FORGE_BATTERY_ROOT": str(Path(td) / "no-battery"),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            }
            cmd = [str(script("forge-agent-sandbox")), "--agent", "--", "/usr/bin/python3", "-I", "-c", code]
            result = None
            for _ in range(2):
                result = run(cmd, env=env, timeout=40)
                if result.returncode == 0 and "bwrap: loopback:" not in result.stdout + result.stderr:
                    break
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("PROTECTED=" + target, result.stdout)
            match = re.search(r"attempts=(\d+)", result.stdout)
            self.assertIsNotNone(match, result.stdout)
            self.assertGreaterEqual(int(match.group(1)), 6)

    def test_outer_sandbox_entry_cannot_be_written_or_replaced(self):
        self.assert_outer_sandbox_path_is_protected("/run/forge-job/helper")

    def test_outer_sandbox_helper_cannot_be_written_or_replaced(self):
        self.assert_outer_sandbox_path_is_protected("/run/forge-job/helper.py")

    def test_outer_sandbox_settings_cannot_be_written_or_replaced(self):
        self.assert_outer_sandbox_path_is_protected("/run/forge-job/config")


class BackupRestoreTests(unittest.TestCase):
    def make_backup_fixture(self, base: Path):
        data = base / "data"
        forgejo_data = data / "forgejo"
        (forgejo_data / "data").mkdir(parents=True)
        bare_repo = forgejo_data / "repos/org/repo.git"
        bare_repo.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "--bare", "--initial-branch=master", str(bare_repo)], check=True, capture_output=True)
        (forgejo_data / "lfs").mkdir()
        (forgejo_data / "lfs/object1").write_text("lfs-data\n", encoding="utf-8")
        (forgejo_data / "attachments").mkdir()
        (forgejo_data / "attachments/note.txt").write_text("attachment\n", encoding="utf-8")
        woodpecker_data = data / "woodpecker"
        woodpecker_data.mkdir(parents=True)
        for db_path, label in ((forgejo_data / "data/forgejo.db", "forgejo-row"), (woodpecker_data / "woodpecker.db", "woodpecker-row")):
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE t (v TEXT)")
            conn.execute("INSERT INTO t (v) VALUES (?)", (label,))
            conn.commit()
            conn.close()
            os.chmod(db_path, 0o600)
        etc = base / "etc"
        (etc / "forgejo/secrets").mkdir(parents=True)
        (etc / "forgejo/app.ini").write_text("; app\nHTTP_ADDR = 127.0.0.1\n", encoding="utf-8")
        (etc / "forgejo/secrets/forgejo.env").write_text("FORGEJO__security__SECRET_KEY=secret-value\n", encoding="utf-8")
        os.chmod(etc / "forgejo/secrets/forgejo.env", 0o600)
        (etc / "woodpecker").mkdir(parents=True)
        (etc / "woodpecker/server.env").write_text("WOODPECKER_OPEN=false\n", encoding="utf-8")
        (etc / "forge").mkdir(parents=True)
        (etc / "forge/forge.env").write_text("FORGE_ROLE=server\n", encoding="utf-8")
        scratch = base / "scratch"
        scratch.mkdir()
        (scratch / ".forge-volume").write_text("forge-scratch-v1\n", encoding="utf-8")
        mountinfo = base / "mountinfo"
        mountinfo.write_text(f"1 0 8:1 / {scratch} rw - ext4 /dev/loop0 rw\n", encoding="utf-8")
        fake_borg = base / "fake-borg"
        fake_borg.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, shutil, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['FAKE_BORG_LOG'], 'a') as handle:\n"
            "    handle.write(json.dumps({'args': args, 'passcommand': os.environ.get('BORG_PASSCOMMAND'), 'rsh': os.environ.get('BORG_RSH')}) + '\\n')\n"
            "cmd = args[0]\n"
            "if cmd == 'list':\n"
            "    sys.exit(0 if os.path.exists(os.environ['FAKE_BORG_MARKER']) else 1)\n"
            "if cmd == 'init':\n"
            "    open(os.environ['FAKE_BORG_MARKER'], 'w').write('x')\n"
            "    sys.exit(0)\n"
            "if cmd == 'create':\n"
            "    if os.environ.get('FAKE_BORG_FAIL') == 'create': sys.exit(9)\n"
            "    shutil.copytree(args[-1], os.environ['FAKE_BORG_ARCHIVE'])\n"
            "    sys.exit(0)\n"
            "if cmd in ('prune', 'compact'):\n"
            "    sys.exit(0)\n"
            "sys.exit(2)\n"
        )
        fake_borg.chmod(0o755)
        env = {
            "FORGE_ROLE": "server",
            "FORGE_SCRATCH_MOUNT": str(scratch),
            "FORGE_SCRATCH_MARKER": str(scratch / ".forge-volume"),
            "FORGE_MOUNTINFO_FILE": str(mountinfo),
            "FORGE_FORGEJO_DATA": str(forgejo_data),
            "FORGE_FORGEJO_DB": str(forgejo_data / "data/forgejo.db"),
            "FORGE_WOODPECKER_DATA": str(woodpecker_data),
            "FORGE_WOODPECKER_DB": str(woodpecker_data / "woodpecker.db"),
            "FORGE_ETC_DIRS": f"/etc/forgejo={etc / 'forgejo'}:/etc/woodpecker={etc / 'woodpecker'}:/etc/forge={etc / 'forge'}",
            "FORGE_BACKUP_STAGE_ROOT": str(base / "stage"),
            "FORGE_BACKUP_PASS_FILE": str(base / "secret/borg.pass"),
            "FORGE_BACKUP_REPO": "fake://x230/backups/forgejo-woodpecker",
            "FORGE_BACKUP_RECEIPT": str(base / "receipt/backup-last.json"),
            "FORGE_BACKUP_KEEP_DAYS": "14",
            "FORGE_BACKUP_ALLOW_INIT": "1",
            "FORGE_BACKUP_PRUNE": "1",
            "FORGE_BORG_BIN": str(fake_borg),
            "FAKE_BORG_LOG": str(base / "borg.log"),
            "FAKE_BORG_MARKER": str(base / "repo.init"),
            "FAKE_BORG_ARCHIVE": str(base / "archive-copy"),
            "FORGE_NOW": "2026-12-26T03:00:00Z",
            "FORGE_STATE_DIR": str(base / "run"),
        }
        return env

    def test_nightly_encrypted_backup_keeps_14_days_and_restores_made_up_data(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.make_backup_fixture(base)
            result = run([str(script("forge-backup"))], env=env)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            pass_file = base / "secret/borg.pass"
            self.assertTrue(pass_file.is_file())
            self.assertEqual(pass_file.stat().st_mode & 0o777, 0o600)
            passphrase = pass_file.read_text(encoding="utf-8").strip()
            self.assertNotIn(passphrase, result.stdout + result.stderr)
            receipt = json.loads((base / "receipt/backup-last.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "ok")
            self.assertEqual(receipt["archive"], "forgejo-woodpecker-20261226T030000Z")
            self.assertEqual(receipt["keep_days"], 14)
            self.assertEqual(receipt["finished_at"], "2026-12-26T03:00:00+00:00")
            self.assertEqual(list((base / "stage").iterdir()), [])
            calls = [json.loads(line) for line in (base / "borg.log").read_text(encoding="utf-8").splitlines()]
            commands = [entry["args"] for entry in calls]
            self.assertTrue(any(cmd[0] == "init" and "--encryption=repokey-blake2" in cmd for cmd in commands))
            self.assertTrue(any(cmd[0] == "create" and cmd[-2] == "fake://x230/backups/forgejo-woodpecker::forgejo-woodpecker-20261226T030000Z" for cmd in commands))
            prune = next(cmd for cmd in commands if cmd[0] == "prune")
            self.assertIn("--keep-within=14d", prune)
            self.assertIn("--keep-daily=14", prune)
            self.assertTrue(any(cmd[0] == "compact" for cmd in commands))
            for call in calls:
                self.assertTrue(call["passcommand"])
                self.assertIn(str(pass_file), call["passcommand"])
                self.assertNotIn(passphrase, " ".join(call["args"]))

            restored = base / "restored"
            restore = run([str(script("forge-restore")), "--snapshot", str(base / "archive-copy"), "--target", str(restored)])
            self.assertEqual(restore.returncode, 0, restore.stderr + restore.stdout)
            forgejo_db = restored / "srv/scratch/forge/forgejo/data/forgejo.db"
            woodpecker_db = restored / "srv/scratch/forge/woodpecker/woodpecker.db"
            for db, expected in ((forgejo_db, "forgejo-row"), (woodpecker_db, "woodpecker-row")):
                conn = sqlite3.connect(db)
                try:
                    row = conn.execute("SELECT v FROM t").fetchone()
                finally:
                    conn.close()
                self.assertEqual(row, (expected,))
            self.assertEqual((restored / "srv/scratch/forge/forgejo/repos/org/repo.git/HEAD").read_text(encoding="utf-8"), "ref: refs/heads/master\n")
            self.assertEqual((restored / "srv/scratch/forge/forgejo/lfs/object1").read_text(encoding="utf-8"), "lfs-data\n")
            self.assertEqual((restored / "etc/forgejo/app.ini").read_text(encoding="utf-8"), "; app\nHTTP_ADDR = 127.0.0.1\n")
            self.assertEqual((restored / "etc/forgejo/secrets/forgejo.env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((restored / "etc/woodpecker/server.env").read_text(encoding="utf-8"), "WOODPECKER_OPEN=false\n")

    def test_restore_refuses_corrupt_database_and_failed_backup_records_failure(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.make_backup_fixture(base)
            result = run([str(script("forge-backup"))], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            bad_snapshot = base / "bad-snapshot"
            shutil.copytree(base / "archive-copy", bad_snapshot)
            (bad_snapshot / "db/forgejo.db").write_bytes(b"broken sqlite" * 50)
            bad_target = base / "bad-target"
            bad = run([str(script("forge-restore")), "--snapshot", str(bad_snapshot), "--target", str(bad_target)])
            self.assertEqual(bad.returncode, 5)
            self.assertIn("restored database", bad.stderr.lower())

            # A failed backup records a failure receipt (never a success receipt) so status turns red at once.
            base2 = base / "second"
            env2 = self.make_backup_fixture(base2)
            env2["FAKE_BORG_FAIL"] = "create"
            failed = run([str(script("forge-backup"))], env=env2)
            self.assertNotEqual(failed.returncode, 0)
            failed_receipt = json.loads((base2 / "receipt/backup-last.json").read_text(encoding="utf-8"))
            self.assertEqual(failed_receipt["status"], "failed")
            self.assertTrue(failed_receipt.get("error"))
            self.assertNotIn("archive", failed_receipt)


    def test_backup_uses_restricted_ssh_key_and_skips_prune_in_append_only_mode(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.make_backup_fixture(base)
            key = base / "backup-key"
            key.write_text("PRIVATE-KEY\n", encoding="utf-8")
            os.chmod(key, 0o600)
            known = base / "known_hosts"
            known.write_text("x230 ssh-ed25519 AAAA\n", encoding="utf-8")
            env["FORGE_BACKUP_REPO"] = "ssh://borgforge@x230/mnt/ironwolf02/backups/forgejo-woodpecker"
            env["FORGE_BACKUP_SSH_KEY"] = str(key)
            env["FORGE_BACKUP_KNOWN_HOSTS"] = str(known)
            env["FORGE_BACKUP_PRUNE"] = "0"
            result = run([str(script("forge-backup"))], env=env)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            calls = [json.loads(line) for line in (base / "borg.log").read_text(encoding="utf-8").splitlines()]
            commands = [entry["args"][0] for entry in calls]
            self.assertIn("create", commands)
            self.assertNotIn("prune", commands)
            self.assertNotIn("compact", commands)
            for entry in calls:
                self.assertIn("ssh -i " + str(key), entry["rsh"])
                self.assertIn("BatchMode=yes", entry["rsh"])
                self.assertIn("StrictHostKeyChecking=yes", entry["rsh"])
                self.assertIn("UserKnownHostsFile=" + str(known), entry["rsh"])
            # Missing key fails closed for an ssh repository.
            env_bad = dict(env, FORGE_BACKUP_SSH_KEY=str(base / "no-key"))
            bad = run([str(script("forge-backup"))], env=env_bad)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("backup SSH key missing", bad.stderr)

    def test_backup_refuses_to_initialise_a_missing_repository(self):
        with tmpdir() as td:
            base = Path(td)
            env = self.make_backup_fixture(base)
            env["FORGE_BACKUP_ALLOW_INIT"] = "0"
            env["FAKE_BORG_MARKER"] = str(base / "does-not-exist")
            result = run([str(script("forge-backup"))], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("refusing to initialise", result.stderr)
            receipt = json.loads((base / "receipt/backup-last.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "failed")
            self.assertIn("refusing to initialise", receipt["error"])
            calls = [json.loads(line)["args"] for line in (base / "borg.log").read_text(encoding="utf-8").splitlines()]
            self.assertFalse(any(cmd[0] == "init" for cmd in calls))


@unittest.skipUnless(shutil.which("borg"), "real borg is required for this test")
class RealBorgBackupRestoreTests(unittest.TestCase):
    def test_generated_backup_passphrase_before_repo_init_matches_first_backup(self):
        with tmpdir() as td:
            base = Path(td)
            env = BackupRestoreTests().make_backup_fixture(base)
            env["FORGE_BORG_BIN"] = shutil.which("borg")
            repo = base / "real-borg-repo"
            env["FORGE_BACKUP_REPO"] = str(repo)
            env["FORGE_BACKUP_ALLOW_INIT"] = "0"
            env["FORGE_BACKUP_PRUNE"] = "0"
            pass_file = Path(env["FORGE_BACKUP_PASS_FILE"])
            generated = run([str(script("forge-secrets-init")), "--role", "backup", "--secrets-dir", str(pass_file.parent)])
            self.assertEqual(generated.returncode, 0, generated.stderr)
            self.assertTrue(pass_file.is_file())
            init_env = dict(os.environ, BORG_PASSCOMMAND="cat " + shlex.quote(str(pass_file)))
            initialised = subprocess.run([shutil.which("borg"), "init", "--encryption=repokey-blake2", str(repo)], env=init_env, text=True, capture_output=True)
            self.assertEqual(initialised.returncode, 0, initialised.stderr)
            backed_up = run([str(script("forge-backup"))], env=env, timeout=90)
            self.assertEqual(backed_up.returncode, 0, backed_up.stderr + backed_up.stdout)
            receipt = json.loads((base / "receipt/backup-last.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "ok")

    def test_real_borg_archive_restores_into_empty_folder_with_owners_modes_databases_and_repositories(self):
        with tmpdir() as td:
            base = Path(td)
            env = BackupRestoreTests().make_backup_fixture(base)
            env["FORGE_BORG_BIN"] = shutil.which("borg")
            env["FORGE_BACKUP_REPO"] = str(base / "real-borg-repo")
            env["FORGE_BACKUP_ALLOW_INIT"] = "1"
            env["FORGE_BACKUP_PASS_FILE"] = str(base / "real-secret/borg.pass")
            for key in ("FAKE_BORG_LOG", "FAKE_BORG_MARKER", "FAKE_BORG_ARCHIVE"):
                env.pop(key, None)
            source_db = base / "data/forgejo/data/forgejo.db"
            source_secret = base / "etc/forgejo/secrets/forgejo.env"
            os.chmod(base / "etc/forgejo/app.ini", 0o644)
            source_db_stat = source_db.stat()
            source_secret_stat = source_secret.stat()
            backup = run([str(script("forge-backup"))], env=env, timeout=90)
            self.assertEqual(backup.returncode, 0, backup.stderr + backup.stdout)
            receipt = json.loads((base / "receipt/backup-last.json").read_text(encoding="utf-8"))
            archive = receipt["archive"]
            self.assertTrue(archive.startswith("forgejo-woodpecker-"))

            restored = base / "empty-restore-folder"
            restore = run([
                str(script("forge-restore")), "--archive", archive,
                "--repo", str(base / "real-borg-repo"),
                "--pass-file", str(base / "real-secret/borg.pass"),
                "--target", str(restored),
            ], timeout=90)
            self.assertEqual(restore.returncode, 0, restore.stderr + restore.stdout)
            self.assertIn("repositories checked", restore.stdout)
            for rel, expected in (
                ("srv/scratch/forge/forgejo/data/forgejo.db", "forgejo-row"),
                ("srv/scratch/forge/woodpecker/woodpecker.db", "woodpecker-row"),
            ):
                path = restored / rel
                conn = sqlite3.connect(path)
                try:
                    self.assertEqual(conn.execute("SELECT v FROM t").fetchone(), (expected,))
                finally:
                    conn.close()
            restored_db = restored / "srv/scratch/forge/forgejo/data/forgejo.db"
            restored_secret = restored / "etc/forgejo/secrets/forgejo.env"
            self.assertEqual(restored_db.stat().st_mode & 0o777, 0o600)
            self.assertEqual(restored_secret.stat().st_mode & 0o777, 0o600)
            self.assertEqual(restored_secret.stat().st_uid, source_secret_stat.st_uid)
            self.assertEqual(restored_secret.stat().st_gid, source_secret_stat.st_gid)
            self.assertEqual(restored_db.stat().st_uid, source_db_stat.st_uid)
            self.assertEqual((restored / "etc/forgejo/app.ini").stat().st_mode & 0o777, 0o644)
            repo = restored / "srv/scratch/forge/forgejo/repos/org/repo.git"
            fsck = subprocess.run(["git", "--git-dir", str(repo), "fsck", "--no-progress", "--no-dangling"], text=True, capture_output=True)
            self.assertEqual(fsck.returncode, 0, fsck.stderr)
            self.assertEqual((repo / "HEAD").read_text(encoding="utf-8"), "ref: refs/heads/master\n")


class PipelineTests(unittest.TestCase):
    def test_lighthouse_test_repo_pipeline_builds_both_extension_artifacts(self):
        pipeline = (ROOT / "all/.local/share/dotcortex/forge/pipelines/lighthouse-extension.yml").read_text(encoding="utf-8")
        self.assertIn("timeout: 20m", pipeline)
        self.assertIn("wxt build -b chrome --mv3", (ROOT / "all/.local/share/dotcortex/forge/lighthouse-test-repo/package.json").read_text(encoding="utf-8"))
        self.assertIn("wxt build -b firefox --mv3", (ROOT / "all/.local/share/dotcortex/forge/lighthouse-test-repo/package.json").read_text(encoding="utf-8"))
        self.assertIn("npm ci --no-audit --no-fund", pipeline)
        self.assertIn("npm run build:chromium", pipeline)
        self.assertIn("npm run build:mozilla", pipeline)
        self.assertIn("npm run package-extension", pipeline)
        self.assertIn("test -s artifacts/caddy-extension-chromium.zip", pipeline)
        self.assertIn("test -s artifacts/caddy-extension-mozilla.xpi", pipeline)
        self.assertIn("sha256sum artifacts/caddy-extension-chromium.zip artifacts/caddy-extension-mozilla.xpi > artifacts/SHA256SUMS", pipeline)
        self.assertIn("FAIL CLOSED: package-lock.json is missing", pipeline)
        self.assertIn("FAIL CLOSED: replace YOUR_PINNED_WXT_VERSION", pipeline)
        self.assertIn("branch: [master]", pipeline)
        # One test repo fixture, local-first page with no remote asset fetches.
        fixture = ROOT / "all/.local/share/dotcortex/forge/lighthouse-test-repo"
        package = json.loads((fixture / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(package["name"], "caddy-lighthouse-test")
        self.assertIn("build:chromium", package["scripts"])
        self.assertIn("build:mozilla", package["scripts"])
        self.assertIn("package-extension", package["scripts"])
        self.assertEqual(package["devDependencies"]["wxt"], "YOUR_PINNED_WXT_VERSION")
        html = (fixture / "entrypoints/newtab/index.html").read_text(encoding="utf-8")
        self.assertIn("Lighthouse test package", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        config = (fixture / "wxt.config.ts").read_text(encoding="utf-8")
        self.assertIn("permissions: ['storage']", config)
        self.assertTrue((fixture / "entrypoints/newtab/main.ts").is_file())
        self.assertTrue((fixture / "README.md").is_file())

    def test_helmastra_recipe_is_left_alone(self):
        existing = ROOT / "all/.local/share/dotcortex/forgejo-woodpecker/pipeline.yml"
        self.assertTrue(existing.is_file())
        text = existing.read_text(encoding="utf-8")
        self.assertIn("Woodpecker CI/CD pipeline", text)
        self.assertNotIn("lighthouse-test-repo", text)


class DocsTests(unittest.TestCase):
    def test_operator_page_is_plain_complete_and_safe(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        self.assertTrue(doc.startswith("# Forgejo and Woodpecker setup"))
        for phrase in (
            "kikin-kushi", "t480s", "x230", "/srv/scratch/forge", "/etc/forgejo",
            "/etc/woodpecker", "/etc/forge", "/etc/cron.d/helmcortex-forge",
            "0600", "TO_BE_VERIFIED", "forge-root-setup", "--apply", "--undo",
            "forge-install-pins", "forge-ctl stop", "forge-ctl status", "forge-status",
            "forge-backup", "forge-restore", "battery", "14-day", "loopback",
            "tailscale serve", "registration disabled", "YOUR_OPERATOR",
            "YOUR_FORGE_ORIGIN", "YOUR_WOODPECKER_ORIGIN", "YOUR_GRPC_HOST",
            "lighthouse-extension.yml", "helmastra recipe",
            "/usr/local/lib/forge-setup/manifest.ssv",
            "forgejo admin user create",
            "Client ID", "Client Secret", "WOODPECKER_FORGEJO_SECRET",
            "borg serve --restrict-to-path", "authorized_keys",
            "random mark", "known_hosts",
        ):
            self.assertIn(phrase, doc, phrase)
        self.assertNotIn("127.0.0.1:9090", doc)
        self.assertNotIn("systemctl", doc)
        self.assertNotIn("root ssh", doc.lower())
        self.assertNotIn("through the local tailnet URL", doc)

    def test_operator_page_describes_the_current_setup_contract_and_is_shorter(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        for phrase in (
            "never stops, starts or restarts a service",
            "forge-ctl stop --role <role>",
            "forge-ctl start --role <role>",
            "finished by running the same apply again",
            "written beside and renamed",
            "state record is written last",
            "carrying exactly what setup would write",
            "unknown or older version is refused",
            "every listener on a wanted TCP port belongs to somebody else",
            "published by hand after the service answers",
            "forge-tailnet-publish --apply",
            "a front never points to a port that is not the present one",
            "start time, user and command line",
            "short bounded wait",
            "/var/log/forge/<role>.log",
            "running build on the agent",
            "running backup on the server",
            "--force",
        ):
            self.assertIn(phrase, doc, phrase)
        self.assertLess(len(doc.splitlines()), 39)
        self.assertLess(len(doc.split()), 2743)

    def test_operator_page_is_in_the_order_that_works(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        anchors = [
            "repeat the same command with `--apply`",
            "forge-install-pins --role server",
            "forge-secrets-init --role backup",
            "borg init --encryption=repokey-blake2",
            "forge-secrets-init --role forgejo --owner forgejo",
            "forgejo admin user create",
            "Then start the server roles by hand with `sudo /usr/local/lib/forge-setup/bin/forge-ctl start`",
            "run one manual `sudo /usr/local/lib/forge-setup/bin/forge-backup`",
            "forge-status` shows `overall=GREEN`",
            "copy the server's generated `WOODPECKER_AGENT_SECRET`",
            "forge-ctl start --role agent",
            "Run `sudo /usr/local/lib/forge-setup/bin/forge-ctl status`",
        ]
        positions = []
        for anchor in anchors:
            position = doc.find(anchor)
            self.assertNotEqual(position, -1, f"missing ordered anchor: {anchor}")
            positions.append(position)
        self.assertEqual(positions, sorted(positions), f"operator page order is wrong: {positions}")
        self.assertEqual(len(positions), len(set(positions)))
        self.assertIn("start gates", doc)
        self.assertIn("hold-", doc)

    def test_admin_create_command_never_puts_password_on_command_line(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        self.assertNotIn("YOUR_ADMIN_PASSWORD", doc)
        self.assertNotIn("--password", doc)
        admin_lines = [line for line in doc.splitlines() if "admin user create" in line]
        self.assertTrue(admin_lines)
        for line in admin_lines:
            self.assertIn("--random-password", line)
            self.assertIn("--must-change-password", line)
        self.assertIn("checked against Forgejo 15.0.15", doc)
        self.assertIn("/proc/<pid>/cmdline", doc)

    def test_backup_account_shell_runs_forced_command_and_ssh_dir_modes_are_given(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        match = re.search(r"useradd[^`]*--shell\s+(\S+)\s+borgforge", doc)
        self.assertIsNotNone(match, "page must give the borgforge useradd command")
        self.assertIn("--user-group", match.group(0), "borgforge group must be created explicitly")
        shell = match.group(1)
        self.assertEqual(shell, "/bin/sh")
        # The documented shell must be able to execute sshd's `shell -c <forced command>`.
        smoke = subprocess.run([shell, "-c", "printf '%s\\n' FORCED_OUTPUT"], text=True, capture_output=True)
        self.assertEqual(smoke.returncode, 0, smoke.stderr)
        self.assertEqual(smoke.stdout.strip(), "FORCED_OUTPUT")
        self.assertIn("~borgforge/.ssh", doc)
        self.assertIn("0700 ~borgforge/.ssh", doc)
        self.assertIn("authorized_keys", doc)
        self.assertIn("mode `0600`", doc)
        backup_prose = (ROOT / "services-forge-backup.org").read_text(encoding="utf-8")
        self.assertNotIn("no-login user", backup_prose)
        self.assertIn("/bin/sh", backup_prose)

    def test_operator_page_says_in_one_sentence_what_a_job_can_and_cannot_reach(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        org = (ROOT / "services-forge.org").read_text(encoding="utf-8")
        sentence = (
            "A job can reach only its workspace, its bounded `/tmp`, the read-only system binaries "
            "and certificates, and the named hosts through its own network namespace; it cannot "
            "reach the operator's home, mail, vaults, `/run/forge`, the agent's environment or "
            "secret, the host network or another job."
        )
        self.assertIn(sentence, doc)
        self.assertIn(sentence.replace("`", "="), org)
        self.assertEqual(sentence.count("."), 1)

    def test_operator_page_describes_play_wait_and_how_to_switch_it_off(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        lines = [line for line in doc.splitlines() if "forge-play-check" in line]
        self.assertEqual(len(lines), 1, "the play wait should be one short paragraph")
        paragraph = lines[0]
        for phrase in (
            "builder waits while you play",
            "reads `/proc` against `/etc/forge/play.conf`",
            "RetroArch", "Steam", "Lutris", "DOSBox", "GameMode",
            "browser started with a named profile folder",
            "Wine helpers and the redstone command window never count",
            "no new build starts",
            "lowest CPU and I/O weight",
            "hard CPU cap",
            "two minutes after the game ends",
            "`waiting: a game is running` in yellow",
            "sends no alert and never names the game",
            "Set `enabled=0` in `/etc/forge/play.conf` to switch this off",
        ):
            self.assertIn(phrase, paragraph)

    def test_operator_page_is_honest_about_service_secrets_and_missing_per_job_memory_limit(self):
        doc = (ROOT / "docs/forge-setup.md").read_text(encoding="utf-8")
        org = (ROOT / "services-forge.org").read_text(encoding="utf-8")
        # borg.pass is root-owned and generated by step 4/first backup, not by service first start.
        self.assertIn("root-owned", doc)
        self.assertIn("/etc/forge/backup/borg.pass", doc)
        self.assertIn("step 4", doc)
        # No promise of a per-job memory limit; say plainly that it is missing.
        for text in (doc, org):
            self.assertIn("no per-job memory limit", text)
        self.assertIn("delegated cgroup", doc)
        # Notes mention TCP and UDP allowlist ports explicitly.
        self.assertIn("TCP and UDP", doc)


class PublicPrivacyTests(unittest.TestCase):
    def test_forge_files_have_no_third_party_personal_note(self):
        banned = [
            "".join(["Ho", "ney"]),
            "".join(["clin", "ical"]),
            "".join(["another", " owner"]),
        ]
        files = [ROOT / "docs/forge-setup.md", ROOT / "tests/test_forge_setup.py"]
        files.extend(sorted(ROOT.glob("services-forge*.org")))
        files.extend(sorted((ROOT / "all/.local/bin").glob("forge-*")))
        files.extend(sorted((ROOT / "all/.local/share/dotcortex/forge").rglob("*")))
        for path in files:
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for term in banned:
                self.assertNotIn(term, text, f"{term!r} found in {path}")


if __name__ == "__main__":
    unittest.main()
