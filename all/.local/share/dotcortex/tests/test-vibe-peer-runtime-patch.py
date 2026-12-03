"""Offline regressions for the Vibe project-discovery patch and helper."""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


HERE = pathlib.Path(__file__).resolve()
HELPER = HERE.parents[3] / "bin" / "vibe-peer-patch-runtime"
PATCH = HERE.parents[2] / "patches" / "vibe-project-discovery.patch"
FIXTURE = pathlib.Path("/tmp/helmastra-ecco-vibe-discovery")


def load_project_module(path):
    for name in (
        "vibe", "vibe.core", "vibe.core.config", "vibe.core.config.layers",
        "vibe.core.paths",
    ):
        sys.modules.setdefault(name, types.ModuleType(name))
    layer = types.ModuleType("vibe.core.config.layer")
    layer.RawConfig = dict
    sys.modules["vibe.core.config.layer"] = layer
    base = types.ModuleType("vibe.core.config.layers._base")

    class BaseTomlConfigLayer:
        def __init__(self, *, name=None):
            self.name = name

    base.BaseTomlConfigLayer = BaseTomlConfigLayer
    sys.modules["vibe.core.config.layers._base"] = base
    models = types.ModuleType("vibe.core.config.models")
    models.normalize_mcp_server_name = lambda value: value
    sys.modules["vibe.core.config.models"] = models
    paths = types.ModuleType("vibe.core.paths._vibe_home")
    paths.VIBE_HOME = types.SimpleNamespace(path=pathlib.Path("/nonexistent-vibe-home"))
    sys.modules["vibe.core.paths._vibe_home"] = paths
    trusted = types.ModuleType("vibe.core.trusted_folders")
    trusted.TrustedFoldersManager = object
    trusted.trusted_folders_manager = object()
    sys.modules["vibe.core.trusted_folders"] = trusted
    spec = importlib.util.spec_from_file_location("patched_project_layer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RuntimePatchHelper(unittest.TestCase):
    def setUp(self):
        if not FIXTURE.is_dir():
            self.skipTest("verbatim installed-module fixture is absent")
        self.temp = tempfile.TemporaryDirectory(prefix="vibe-patch-")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name) / "vibe"
        shutil.copytree(FIXTURE, self.root)
        self.env = mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": str(pathlib.Path(self.temp.name) / "state")}
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_helper(self, *extra):
        return subprocess.run(
            [sys.executable, str(HELPER), "--vibe-root", str(self.root), *extra],
            text=True,
            capture_output=True,
        )

    def test_dry_run_then_apply_then_idempotent_with_private_backup(self):
        planned = self.run_helper("--dry-run")
        self.assertEqual(planned.returncode, 0, planned.stderr)
        self.assertTrue(json.loads(planned.stdout)["would_apply"])
        applied = self.run_helper()
        self.assertEqual(applied.returncode, 0, applied.stderr)
        payload = json.loads(applied.stdout)
        self.assertTrue(payload["changed"])
        backup = pathlib.Path(payload["backup"])
        self.assertEqual(backup.stat().st_mode & 0o077, 0)
        for name in (
            "core__config__layers__project.py",
            "app_server___session_config_cache.py",
        ):
            copied = backup / name
            self.assertTrue(copied.is_file())
            self.assertEqual(copied.stat().st_mode & 0o077, 0)
        again = self.run_helper()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertFalse(json.loads(again.stdout)["changed"])
        self.assertEqual(json.loads(again.stdout)["state"], "already-patched")

    def test_unknown_drift_is_refused_without_touching_files(self):
        target = self.root / "core" / "config" / "layers" / "project.py"
        original = target.read_bytes()
        target.write_bytes(original + b"# local drift\n")
        result = self.run_helper()
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown upstream drift", result.stderr)
        self.assertEqual(target.read_bytes(), original + b"# local drift\n")
        self.assertFalse((pathlib.Path(self.temp.name) / "state").exists())

    def test_session_cache_uses_shared_bounded_discovery(self):
        self.assertEqual(self.run_helper().returncode, 0)
        source = (self.root / "app_server" / "_session_config_cache.py").read_text()
        self.assertIn("discover_project_config(", source)
        self.assertNotIn("next((path for path in candidates if path.is_file())", source)


class DiscoverySemantics(unittest.TestCase):
    def setUp(self):
        if not FIXTURE.is_dir():
            self.skipTest("verbatim installed-module fixture is absent")
        self.temp = tempfile.TemporaryDirectory(prefix="vibe-discovery-")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        package = self.root / "vibe"
        shutil.copytree(FIXTURE, package)
        self.layers = package / "core" / "config" / "layers"
        os.environ["XDG_STATE_HOME"] = str(self.root / "state")
        applied = subprocess.run(
            [sys.executable, str(HELPER), "--vibe-root", str(package)],
            text=True,
            capture_output=True,
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.module = load_project_module(self.layers / "project.py")

    def discover(self, candidates, denied, existing=()):
        def fake_is_file(path):
            if path in denied:
                raise PermissionError(str(path))
            return path in existing

        with mock.patch.object(pathlib.Path, "is_file", autospec=True, side_effect=fake_is_file):
            return self.module.discover_project_config(self.root, candidates)

    def test_accessible_workspace_config_wins_even_with_denied_ancestor(self):
        candidates = [
            self.root / ".vibe" / "config.toml",
            self.root.parent / ".vibe" / "config.toml",
        ]
        self.assertEqual(
            self.discover(candidates, {candidates[1]}, {candidates[0]}),
            candidates[0],
        )

    def test_denied_ancestor_terminates_inheritance(self):
        candidates = [
            self.root / ".vibe" / "config.toml",
            self.root.parent / ".vibe" / "config.toml",
            self.root.parent.parent / ".vibe" / "config.toml",
        ]
        self.assertIsNone(self.discover(candidates, {candidates[1]}))

    def test_actual_workspace_permission_error_propagates(self):
        candidates = [self.root / ".vibe" / "config.toml"]
        with self.assertRaises(PermissionError):
            self.discover(candidates, {candidates[0]})

    def test_normal_no_config_returns_none(self):
        candidates = [
            self.root / ".vibe" / "config.toml",
            self.root.parent / ".vibe" / "config.toml",
        ]
        self.assertIsNone(self.discover(candidates, set()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
