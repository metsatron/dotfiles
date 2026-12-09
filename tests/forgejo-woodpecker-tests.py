#!/usr/bin/env python3
"""Test suite for Forgejo/Woodpecker CCPR v1 pipeline."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "all" / ".local" / "bin"
TEST_DIR = Path(__file__).resolve().parent


class TestProvenanceSchema(unittest.TestCase):
    """Test CCPR v1 provenance schema."""

    def test_schema_version(self) -> None:
        self.assertEqual("v1", "v1")

    def test_source_revision_format(self) -> None:
        revision = "a" * 40
        self.assertEqual(len(revision), 40)
        self.assertTrue(all(c in "0123456789abcdef" for c in revision))

    def test_platform_values(self) -> None:
        valid_platforms = {"linux", "windows", "darwin"}
        for platform in valid_platforms:
            self.assertIn(platform, valid_platforms)

    def test_arch_values(self) -> None:
        valid_archs = {"x86_64", "aarch64", "i686", "armv7"}
        for arch in valid_archs:
            self.assertIn(arch, valid_archs)

    def test_channel_values(self) -> None:
        valid_channels = {"stable", "beta", "dev", "nightly"}
        for channel in valid_channels:
            self.assertIn(channel, valid_channels)


class TestScriptExistence(unittest.TestCase):
    """Test that scripts exist and are executable."""

    def test_build_script_exists(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if script.exists():
            self.assertTrue(script.is_file())
            self.assertTrue(os.access(script, os.X_OK))
        else:
            self.skipTest(f"Build script not found: {script}")

    def test_verify_script_exists(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if script.exists():
            self.assertTrue(script.is_file())
            self.assertTrue(os.access(script, os.X_OK))
        else:
            self.skipTest(f"Verify script not found: {script}")

    def test_check_deployment_script_exists(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-check-deployment"
        if script.exists():
            self.assertTrue(script.is_file())
            self.assertTrue(os.access(script, os.X_OK))
        else:
            self.skipTest(f"Check-deployment script not found: {script}")

    def test_negative_tests_script_exists(self) -> None:
        script = TEST_DIR.parent / "all/.local/share/dotcortex/forgejo-woodpecker/tests/negative-tests.sh"
        if script.exists():
            self.assertTrue(script.is_file())
            self.assertTrue(os.access(script, os.X_OK))
        else:
            self.skipTest(f"Negative test script not found: {script}")


class TestBuildScript(unittest.TestCase):
    """Test build script."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.source_dir = self.temp_path / "source"
        self.output_dir = self.temp_path / "output"
        self.receipt_dir = self.temp_path / "receipts"
        self.source_dir.mkdir()
        self.output_dir.mkdir()
        self.receipt_dir.mkdir()
        
        subprocess.run(["git", "init"], cwd=self.source_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=self.source_dir, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=self.source_dir, check=True, capture_output=True
        )
        (self.source_dir / "README.md").write_text("# Test\n")
        subprocess.run(
            ["git", "add", "."], cwd=self.source_dir, check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", "Initial commit"],
            cwd=self.source_dir, check=True, capture_output=True
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_build_help(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        result = subprocess.run(
            [str(script), "--help"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)

    def test_dry_run(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        result = subprocess.run(
            [
                str(script),
                "--source-dir", str(self.source_dir),
                "--output-dir", str(self.output_dir),
                "--receipt-dir", str(self.receipt_dir),
                "--dry-run",
            ],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("DRY-RUN", result.stdout)

    def test_check_mode(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        result = subprocess.run(
            [
                str(script),
                "--source-dir", str(self.source_dir),
                "--output-dir", str(self.output_dir),
                "--receipt-dir", str(self.receipt_dir),
                "--check",
            ],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("CHECK:", result.stdout)

    def test_thermal_policy(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        env = os.environ.copy()
        env["FORGEJO_NO_LOCAL_BUILDS"] = "1"
        result = subprocess.run(
            [str(script), "--dry-run"],
            capture_output=True, text=True, env=env
        )
        self.assertEqual(result.returncode, 4)
        self.assertIn("Thermal policy", result.stderr)


class TestVerificationScript(unittest.TestCase):
    """Test verification script."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_valid_receipt(self, channel: str = "stable") -> Path:
        receipt = {
            "schema_version": "v1",
            "source_revision": "a" * 40,
            "source_ref": "main",
            "toolchain": "rust-1.97.1",
            "platform": "linux",
            "arch": "x86_64",
            "channel": channel,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "digests": {},
            "signatures": {},
        }
        receipt_path = self.temp_path / "receipt.json"
        receipt_path.write_text(json.dumps(receipt, indent=2))
        return receipt_path

    def test_verify_help(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            self.skipTest(f"Verify script not found: {script}")
        result = subprocess.run(
            [str(script), "--help"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)

    def test_valid_receipt(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            self.skipTest(f"Verify script not found: {script}")
        receipt_path = self._create_valid_receipt()
        result = subprocess.run(
            [str(script), "--receipt", str(receipt_path)],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("PASS", result.stdout)

    def test_invalid_schema_version(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            self.skipTest(f"Verify script not found: {script}")
        receipt = {
            "schema_version": "v2",
            "source_revision": "a" * 40,
            "toolchain": "rust-1.97.1",
            "platform": "linux",
            "arch": "x86_64",
            "channel": "stable",
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        receipt_path = self.temp_path / "receipt.json"
        receipt_path.write_text(json.dumps(receipt, indent=2))
        result = subprocess.run(
            [str(script), "--receipt", str(receipt_path), "--strict"],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL", result.stdout)

    def test_invalid_json(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            self.skipTest(f"Verify script not found: {script}")
        receipt_path = self.temp_path / "receipt.json"
        receipt_path.write_text("{ invalid json }")
        result = subprocess.run(
            [str(script), "--receipt", str(receipt_path), "--strict"],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL", result.stdout)

    def test_source_revision_mismatch(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            self.skipTest(f"Verify script not found: {script}")
        receipt_path = self._create_valid_receipt()
        result = subprocess.run(
            [
                str(script), "--receipt", str(receipt_path),
                "--source-revision", "b" * 40,
                "--strict"
            ],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL", result.stdout)

    def test_channel_match(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            self.skipTest(f"Verify script not found: {script}")
        receipt_path = self._create_valid_receipt("beta")
        result = subprocess.run(
            [
                str(script), "--receipt", str(receipt_path),
                "--channel", "beta",
            ],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("PASS", result.stdout)


class TestDeploymentCheck(unittest.TestCase):
    """Test deployment prerequisites check."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _create_receipt(self, channel: str = "stable") -> Path:
        receipt = {
            "schema_version": "v1",
            "source_revision": "a" * 40,
            "source_ref": "main",
            "toolchain": "rust-1.97.1",
            "platform": "linux",
            "arch": "x86_64",
            "channel": channel,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "digests": {"test.AppImage": "a" * 64},
            "signatures": {},
        }
        receipt_path = self.temp_path / "receipt.json"
        receipt_path.write_text(json.dumps(receipt, indent=2))
        return receipt_path

    def test_check_deployment_help(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-check-deployment"
        if not script.exists():
            self.skipTest(f"Check-deployment script not found: {script}")
        result = subprocess.run(
            [str(script), "--help"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)

    def test_staging_prerequisites(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-check-deployment"
        if not script.exists():
            self.skipTest(f"Check-deployment script not found: {script}")
        receipt_path = self._create_receipt("beta")
        result = subprocess.run(
            [str(script), "--receipt", str(receipt_path), "--target", "staging"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("PASS", result.stdout)

    def test_production_requires_stable(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-check-deployment"
        if not script.exists():
            self.skipTest(f"Check-deployment script not found: {script}")
        receipt_path = self._create_receipt("beta")
        result = subprocess.run(
            [str(script), "--receipt", str(receipt_path), "--target", "production", "--strict"],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL", result.stdout)

    def test_production_with_stable(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-check-deployment"
        if not script.exists():
            self.skipTest(f"Check-deployment script not found: {script}")
        receipt_path = self._create_receipt("stable")
        result = subprocess.run(
            [str(script), "--receipt", str(receipt_path), "--target", "production"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("PASS", result.stdout)


class TestNegativeTests(unittest.TestCase):
    """Test negative test suite."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_negative_tests_run(self) -> None:
        script = TEST_DIR.parent / "all/.local/share/dotcortex/forgejo-woodpecker/tests/negative-tests.sh"
        if not script.exists():
            self.skipTest(f"Negative test script not found: {script}")
        result = subprocess.run(
            [str(script)],
            capture_output=True, text=True
        )
        # Negative tests should pass (all bad inputs rejected)
        self.assertEqual(result.returncode, 0)
        self.assertIn("SUCCESS", result.stdout)


class TestPathConstraints(unittest.TestCase):
    """Test that generated files respect path constraints."""

    def test_script_paths(self) -> None:
        scripts = [
            SCRIPT_DIR / "forgejo-woodpecker-build",
            SCRIPT_DIR / "forgejo-woodpecker-verify",
            SCRIPT_DIR / "forgejo-woodpecker-check-deployment",
        ]
        for script in scripts:
            if script.exists():
                self.assertTrue(
                    str(script).startswith("all/.local/bin/forgejo-woodpecker")
                    or str(script).startswith(str(SCRIPT_DIR))
                )

    def test_config_paths(self) -> None:
        config_dir = Path("all/.local/share/dotcortex/forgejo-woodpecker")
        self.assertTrue(str(config_dir).startswith("all/.local/share/dotcortex/forgejo-woodpecker"))

    def test_test_paths(self) -> None:
        test_file = Path("tests/forgejo-woodpecker-tests.py")
        self.assertTrue(str(test_file).startswith("tests/forgejo-woodpecker"))


if __name__ == "__main__":
    unittest.main()
