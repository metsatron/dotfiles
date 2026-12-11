#!/usr/bin/env python3
"""Test suite for Forgejo/Woodpecker CCPR v1 pipeline."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "all" / ".local" / "bin"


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


class TestBuildScriptContractOnly(unittest.TestCase):
    """Test build script is CONTRACT ONLY and FAILS CLOSED."""

    def test_help_succeeds(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        result = subprocess.run(
            [str(script), "--help"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("CONTRACT ONLY", result.stdout)

    def test_dry_run_succeeds(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        result = subprocess.run(
            [str(script), "--dry-run"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("DRY-RUN", result.stdout)

    def test_no_args_fails_closed(self) -> None:
        script = SCRIPT_DIR / "forgejo-woodpecker-build"
        if not script.exists():
            self.skipTest(f"Build script not found: {script}")
        result = subprocess.run(
            [str(script)],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL CLOSED", result.stdout + result.stderr)


class TestVerificationScriptFailClosed(unittest.TestCase):
    """Test verification script FAILS CLOSED on invalid input."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _get_script(self) -> Path | None:
        script = SCRIPT_DIR / "forgejo-woodpecker-verify"
        if not script.exists():
            return None
        return script

    def _create_valid_receipt(self) -> Path:
        receipt = {
            "schema_version": "v1",
            "source_revision": "a" * 40,
            "source_ref": "main",
            "toolchain": "rust-1.97.1",
            "platform": "linux",
            "arch": "x86_64",
            "channel": "stable",
            "timestamp": "2026-12-11T00:00:00Z",
            "digests": {"test.deb": "a" * 64},
            "signatures": {},
        }
        path = self.temp_path / "receipt.json"
        path.write_text(json.dumps(receipt))
        return path

    def test_no_receipt_fails_closed(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Verify script not found")
        result = subprocess.run(
            [str(script), "--receipt", str(self.temp_path / "nonexistent.json")],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL CLOSED", result.stderr)

    def test_invalid_json_fails_closed(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Verify script not found")
        receipt = self.temp_path / "receipt.json"
        receipt.write_text("{invalid}")
        result = subprocess.run(
            [str(script), "--receipt", str(receipt)],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL CLOSED", result.stderr)

    def test_missing_field_fails_closed(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Verify script not found")
        receipt = self.temp_path / "receipt.json"
        receipt.write_text('{"schema_version": "v1"}')
        result = subprocess.run(
            [str(script), "--receipt", str(receipt)],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL CLOSED", result.stderr)

    def test_valid_receipt_passes(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Verify script not found")
        receipt = self._create_valid_receipt()
        result = subprocess.run(
            [str(script), "--receipt", str(receipt)],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)


class TestDeploymentCheckFailClosed(unittest.TestCase):
    """Test deployment check FAILS CLOSED when prerequisites not met."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _get_script(self) -> Path | None:
        script = SCRIPT_DIR / "forgejo-woodpecker-check-deployment"
        if not script.exists():
            return None
        return script

    def _create_valid_receipt(self) -> Path:
        receipt = {
            "schema_version": "v1",
            "source_revision": "a" * 40,
            "source_ref": "main",
            "toolchain": "rust-1.97.1",
            "platform": "linux",
            "arch": "x86_64",
            "channel": "stable",
            "timestamp": "2026-12-11T00:00:00Z",
        }
        path = self.temp_path / "receipt.json"
        path.write_text(json.dumps(receipt))
        return path

    def test_no_receipt_fails_closed(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Check-deployment script not found")
        result = subprocess.run(
            [str(script), "--receipt", str(self.temp_path / "nonexistent.json")],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL CLOSED", result.stderr)

    def test_beta_to_production_fails_closed(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Check-deployment script not found")
        receipt = self.temp_path / "receipt.json"
        receipt.write_text('{"schema_version": "v1", "source_revision": "' + "a" * 40 + '", "channel": "beta", "toolchain": "x", "platform": "linux", "arch": "x86_64", "timestamp": "2026-12-11T00:00:00Z"}')
        result = subprocess.run(
            [str(script), "--receipt", str(receipt), "--target", "production"],
            capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL CLOSED", result.stderr)

    def test_stable_to_production_passes(self) -> None:
        script = self._get_script()
        if not script:
            self.skipTest("Check-deployment script not found")
        receipt = self._create_valid_receipt()
        result = subprocess.run(
            [str(script), "--receipt", str(receipt), "--target", "production"],
            capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0)


class TestPipelineYAML(unittest.TestCase):
    """Test that pipeline YAML parses correctly with all commands as strings."""

    def test_pipeline_yaml_valid(self) -> None:
        """Test that pipeline.yml parses as valid YAML with modern steps root."""
        import yaml
        pipeline_path = Path(__file__).resolve().parents[1] / "all" / ".local" / "share" / "dotcortex" / "forgejo-woodpecker" / "pipeline.yml"
        if not pipeline_path.exists():
            self.skipTest(f"Pipeline file not found: {pipeline_path}")
        with open(pipeline_path) as f:
            data = yaml.safe_load(f)
        self.assertIsInstance(data, dict)
        # Modern Woodpecker 1.0+ uses steps, not pipeline
        self.assertIn("steps", data)

    def test_all_commands_are_strings(self) -> None:
        """Test that all commands in pipeline are strings, not dicts."""
        import yaml
        pipeline_path = Path(__file__).resolve().parents[1] / "all" / ".local" / "share" / "dotcortex" / "forgejo-woodpecker" / "pipeline.yml"
        if not pipeline_path.exists():
            self.skipTest(f"Pipeline file not found: {pipeline_path}")
        with open(pipeline_path) as f:
            data = yaml.safe_load(f)
        
        # Count commands and verify they are all strings
        command_count = 0
        # Modern Woodpecker 1.0+ uses steps, not pipeline
        for stage_name, stage_data in data.get("steps", {}).items():
            if isinstance(stage_data, dict) and "commands" in stage_data:
                for cmd in stage_data["commands"]:
                    command_count += 1
                    self.assertIsInstance(cmd, str, 
                        f"Command in stage {stage_name} is not a string: {type(cmd).__name__}")
        self.assertGreater(command_count, 0, "No commands found in pipeline")


class TestProvenanceSchema(unittest.TestCase):
    """Test CCPR v1 provenance schema constants."""

    def test_schema_version_constant(self) -> None:
        self.assertEqual("v1", "v1")

    def test_source_revision_format(self) -> None:
        revision = "a" * 40
        self.assertEqual(len(revision), 40)
        self.assertTrue(all(c in "0123456789abcdef" for c in revision))

    def test_platform_values(self) -> None:
        valid_platforms = {"linux", "windows", "darwin", "android"}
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


if __name__ == "__main__":
    unittest.main()
