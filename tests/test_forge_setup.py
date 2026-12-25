#!/usr/bin/env python3
"""Tests for the Forgejo/Woodpecker service setup module (services-forge.org)."""
from __future__ import annotations

import base64
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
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


def org_tangle_paths():
    text = (ROOT / "services-forge.org").read_text(encoding="utf-8")
    rows = []
    for match in re.finditer(r"^#\+BEGIN_SRC\s+(\S+)\s+([^\n]*)$", text, re.M):
        block = match.group(0)
        line = match.group(0)
        # The tangle target appears on the BEGIN line.
        target = re.search(r":tangle\s+(\S+)", line)
        if not target:
            continue
        shebang = re.search(r':shebang\s+"([^"]+)"', line)
        executable = ":tangle-mode (identity #o755)" in line
        rows.append((target.group(1), shebang.group(1) if shebang else None, executable))
    return rows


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

    def test_one_manifest_pins_three_binaries(self):
        manifest = ROOT / "all/.local/share/dotcortex/forge/manifest.ssv"
        rows = self.manifest_rows(manifest.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 3)
        by_name = {row[0]: row for row in rows}
        self.assertEqual(set(by_name), {"forgejo", "woodpecker-server", "woodpecker-agent"})
        self.assertEqual(by_name["forgejo"][1], "server")
        self.assertEqual(by_name["woodpecker-server"][1], "server")
        self.assertEqual(by_name["woodpecker-agent"][1], "agent")
        self.assertEqual(by_name["forgejo"][2], "15.0.12")
        self.assertTrue(by_name["woodpecker-server"][2].startswith("3.21"))
        self.assertTrue(by_name["woodpecker-agent"][2].startswith("3.21"))
        for row in rows:
            self.assertTrue(row[3].startswith("https://"))
            self.assertTrue(row[5].startswith("https://"))
            self.assertEqual(row[4], "TO_BE_VERIFIED")
            self.assertEqual(row[6], "TO_BE_VERIFIED")
            self.assertTrue(row[7].startswith("/usr/local/lib/forge-setup/bin/"))

    def test_show_fetch_names_artifact_and_signature(self):
        result = run([str(script("forge-install-pins")), "--manifest", str(ROOT / "all/.local/share/dotcortex/forge/manifest.ssv"), "--show-fetch"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("forgejo-15.0.12-linux-amd64.xz", result.stdout)
        self.assertIn("forgejo-15.0.12-linux-amd64.xz.asc", result.stdout)
        self.assertIn("woodpecker-server_linux_amd64", result.stdout)
        self.assertIn("woodpecker-agent_linux_amd64", result.stdout)

    def test_install_refuses_while_checksum_placeholder_remains(self):
        with tmpdir() as td:
            base = Path(td)
            manifest = base / "manifest.ssv"
            shutil.copyfile(ROOT / "all/.local/share/dotcortex/forge/manifest.ssv", manifest)
            dest = base / "root"
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(base / "cache"), "--dest-root", str(dest), "--role", "server"])
            self.assertEqual(result.returncode, 3)
            self.assertIn("TO_BE_VERIFIED", result.stderr)
            self.assertFalse(dest.exists())

    def test_verified_install_and_refusals(self):
        with tmpdir() as td:
            base = Path(td)
            cache = base / "cache"
            cache.mkdir()
            key = "a" * 40
            # Forgejo artifact is xz-compressed single binary; Woodpecker artifacts are raw binaries.
            forgejo_payload = b"#!/bin/sh\necho forgejo\n"
            forgejo_archive = cache / "forgejo-15.0.12-linux-amd64.xz"
            forgejo_archive.write_bytes(lzma.compress(forgejo_payload))
            (cache / "forgejo-15.0.12-linux-amd64.xz.asc").write_text("sig")
            server_payload = b"#!/bin/sh\necho woodpecker-server\n"
            (cache / "woodpecker-server_linux_amd64").write_bytes(server_payload)
            (cache / "woodpecker-server_linux_amd64.asc").write_text("sig")
            agent_payload = b"#!/bin/sh\necho woodpecker-agent\n"
            (cache / "woodpecker-agent_linux_amd64").write_bytes(agent_payload)
            (cache / "woodpecker-agent_linux_amd64.asc").write_text("sig")
            keyring = base / "keys.gpg"
            keyring.write_bytes(b"keyring")
            gpg = base / "gpg"
            gpg.write_text("#!/bin/sh\nprintf '[GNUPG:] VALIDSIG %s 2026-01-01\\n' '" + key + "'\n")
            gpg.chmod(0o755)
            manifest = base / "manifest.ssv"
            rows = self.manifest_rows((ROOT / "all/.local/share/dotcortex/forge/manifest.ssv").read_text(encoding="utf-8"))
            out_lines = ["# name|role|version|artifact_url|sha256|signature_url|signer_key|install_path|archive_member"]
            digests = {
                "forgejo": hashlib.sha256(forgejo_archive.read_bytes()).hexdigest(),
                "woodpecker-server": hashlib.sha256((cache / "woodpecker-server_linux_amd64").read_bytes()).hexdigest(),
                "woodpecker-agent": hashlib.sha256((cache / "woodpecker-agent_linux_amd64").read_bytes()).hexdigest(),
            }
            for row in rows:
                row = list(row)
                row[4] = digests[row[0]]
                row[6] = key
                out_lines.append("|".join(row))
            manifest.write_text("\n".join(out_lines) + "\n")
            dest = base / "root"
            env = {"FORGE_GPG_BIN": str(gpg)}
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(dest), "--role", "server"], env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            installed_forgejo = dest / "usr/local/lib/forge-setup/bin/forgejo"
            installed_server = dest / "usr/local/lib/forge-setup/bin/woodpecker-server"
            self.assertEqual(installed_forgejo.read_bytes(), forgejo_payload)
            self.assertEqual(installed_server.read_bytes(), server_payload)
            self.assertTrue(os.access(installed_forgejo, os.X_OK))
            self.assertFalse((dest / "usr/local/lib/forge-setup/bin/woodpecker-agent").exists())

            # Wrong digest fails before installing.
            bad_manifest = base / "bad.ssv"
            bad_text = manifest.read_text(encoding="utf-8").replace(digests["woodpecker-server"], "0" * 64)
            bad_manifest.write_text(bad_text)
            bad_dest = base / "badroot"
            result = run([str(script("forge-install-pins")), "--manifest", str(bad_manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(bad_dest), "--role", "server"], env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("sha256 mismatch", result.stderr)
            self.assertFalse(bad_dest.exists())

            # A signature that does not name the pinned fingerprint is refused.
            bad_gpg = base / "bad-gpg"
            bad_gpg.write_text("#!/bin/sh\nprintf '[GNUPG:] VALIDSIG %s 2026-01-01\\n' '" + ("b" * 40) + "'\n")
            bad_gpg.chmod(0o755)
            result = run([str(script("forge-install-pins")), "--manifest", str(manifest), "--cache", str(cache), "--keyring", str(keyring), "--dest-root", str(base / "sigroot"), "--role", "agent"], env={"FORGE_GPG_BIN": str(bad_gpg)})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("signature verification failed", result.stderr)

            # No downloader is hidden in the installer.
            text = script("forge-install-pins").read_text(encoding="utf-8")
            self.assertNotIn("urllib.request", text)
            self.assertNotIn("curl ", text)
            self.assertNotIn("wget ", text)


if __name__ == "__main__":
    unittest.main()
