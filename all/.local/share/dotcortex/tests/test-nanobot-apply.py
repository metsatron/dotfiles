"""Offline Nano apply fixtures; the installer is a local copy/log fixture only."""
from pathlib import Path
import base64
import csv
import difflib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

REPO = Path(os.environ["NANOBOT_TEST_REPO"]) if "NANOBOT_TEST_REPO" in os.environ else Path(__file__).resolve().parents[5]
ARCHIVE = Path(os.environ["NANOBOT_TEST_ARCHIVE"])
PYTHON = sys.executable or shutil.which("python3")
if not PYTHON:
    raise RuntimeError("python3 interpreter path is unavailable")
APPLY = REPO / "linux/.local/bin/nanobot-apply"
HEALTH = REPO / "linux/.local/bin/nanobot-health"
MANAGED = ("agent/autocompact.py", "channels/telegram/runtime.py", "agent/tools/execution.py",
           "agent/tools/registry.py", "agent/loop.py", "cli/gateway_runtime.py",
           "providers/base.py", "providers/factory.py", "providers/openai_compat_provider.py",
           "agent/tools/search_isolation.py")

def write_record(root):
    # A real install ships its own RECORD; the fixture must too, or a healthy
    # tree is indistinguishable from one whose metadata was lost. Digests are
    # urlsafe base64 of the raw sha256, exactly as the wheel writes them.
    def entry(path):
        raw = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b"=")
        return ["nanobot/"+str(path.relative_to(root/"nanobot")),"sha256="+raw.decode(),""]
    rows=[entry(p) for p in sorted((root/"nanobot").rglob("*")) if p.is_file() and not p.is_symlink()]
    dist=root/"nanobot_ai-0.3.5.dist-info";dist.mkdir(exist_ok=True)
    with (dist/"RECORD").open("w",newline="") as handle: csv.writer(handle).writerows(rows)

class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="nano-preflight-fixture-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.live = self.root / "live"
        self.workspace = self.live / "workspace"
        self.venv = self.workspace / ".venv"
        self.site = self.venv / "site"
        self.config = self.live / "config/config.json"
        self.workspace.mkdir(parents=True)
        self.config.parent.mkdir(parents=True)
        self.config.parent.chmod(0o751)
        self.config.write_text(json.dumps(dict(agents=dict(defaults=dict(modelPreset="chosen", idleCompactAfterMinutes=15)),
             modelPresets=dict(chosen=dict(model="user-model",provider="user-provider")),
             providers=dict(selected=dict(apiKey="private-fixture",apiBase="${PRIVATE_ENDPOINT}")),
             channels=dict(telegram=dict(token="private-fixture-token")),unknownNative=dict(pairing="fixture"))))
        self.config.chmod(0o640)
        self.template = self.root / "template.json"
        self.template.write_text(json.dumps(dict(agents=dict(defaults=dict(modelPreset="template",idleCompactAfterMinutes=0,idleCompactCheckIntervalSeconds=60)),
             modelPresets=dict(template=dict(model="template-model",provider="template-provider")),
             channels=dict(telegram=dict(token="${TOKEN}", enabled=True)),tools=dict(restrictToWorkspace=False))))
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.patches=[]
        for name in ("cache-policy","voice-reply","tool-isolation","idle-prompt","mistral-compat"):
            p=self.inputs / (name+".patch")
            shutil.copyfile(REPO / ("all/.bots/patches/nanobot-"+name+".patch"),p)
            self.patches.append(p)
        self.seam=self.inputs / "search.py"
        shutil.copyfile(REPO / "all/.bots/patches/nanobot-search-isolation.py",self.seam)
        self.pristine=self.root / "pristine"
        with tarfile.open(ARCHIVE) as tar:tar.extractall(self.pristine,filter="data")
        self.package=self.pristine / "nanobot_ai-0.3.5/nanobot"
        self.site.mkdir(parents=True)
        shutil.copytree(self.package,self.site / "nanobot")
        write_record(self.site)
        self.stamp=self.venv / ".dotcortex-runtime-patches.sha256"
        self.stamp.write_bytes(b"old-stamp\n")
        self.dist=self.site / ".fixture-dist";self.dist.write_text("0.3.5")
        self.native={}
        for name in ("SOUL.md","USER.md","memory/MEMORY.md","HEARTBEAT.md",".nanobot/session/state.json",".nanobot/cron/jobs.json"):
            p=self.workspace/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(("native-fixture-"+name).encode());p.chmod(0o640)
            self.native[name]=p.read_bytes()
        bindir=self.venv / "bin";bindir.mkdir()
        python=bindir / "python"
        python.write_text('#!'+PYTHON+'\nimport os,sys,json\nfrom pathlib import Path\n'
            'if len(sys.argv)>2 and sys.argv[1]=="-c" and "site.getsitepackages" in sys.argv[2]:\n'
            ' if os.environ.get("FIXTURE_DRIFT_INPUT"): Path(os.environ["FIXTURE_DRIFT_INPUT"]).write_text("drift")\n'
            ' print(json.dumps([os.environ["FIXTURE_SITE"],os.environ.get("FIXTURE_VERSION") or (Path(os.environ["FIXTURE_SITE"])/".fixture-dist").read_text().strip() if (Path(os.environ["FIXTURE_SITE"])/".fixture-dist").is_file() else None]))\n'
            'else: raise SystemExit("unexpected fixture python call")\n')
        python.chmod(0o755)
        cli=bindir / "nanobot";cli.write_text('#!/bin/sh\necho "forbidden native initialization" >&2\nexit 99\n');cli.chmod(0o755)
        home=self.root / "home"; tools=home / ".local/bin";tools.mkdir(parents=True)
        shim=self.root / "python-shim";shim.write_bytes(python.read_bytes());shim.chmod(0o755)
        uv=tools / "uv"
        uv.write_text('#!'+PYTHON+'\nimport os,sys,json,shutil,csv,hashlib,base64,signal,time\nfrom pathlib import Path\n'
            'with Path(os.environ["FIXTURE_INSTALLER_LOG"]).open("a") as log: log.write(json.dumps(sys.argv[1:])+"\\n")\n'
            'if os.environ.get("FIXTURE_INSTALLER_FAIL"): raise SystemExit(31)\n'
            'if sys.argv[1:2]==["venv"]:\n'
            ' bindir=Path(os.environ["FIXTURE_VENV"])/"bin"; bindir.mkdir(parents=True,exist_ok=True)\n'
            ' shutil.copyfile(os.environ["FIXTURE_PYTHON_SHIM"],bindir/"python"); os.chmod(bindir/"python",0o755)\n'
            ' raise SystemExit(0)\n'
            'if sys.argv[1:3]==["pip","install"]:\n'
            ' source=Path(os.environ["FIXTURE_PRISTINE"]); target=Path(os.environ["FIXTURE_SITE"])/"nanobot"\n'
            ' shutil.copytree(source,target,dirs_exist_ok=True)\n'
            ' (target.parent/".fixture-dist").write_text("0.3.5")\n'
            ' rows=[["nanobot/"+str(p.relative_to(target)),"sha256="+base64.urlsafe_b64encode(hashlib.sha256(p.read_bytes()).digest()).rstrip(b"=").decode(),""] for p in sorted(target.rglob("*")) if p.is_file()]\n'
            ' dist=target.parent/"nanobot_ai-0.3.5.dist-info"; dist.mkdir(exist_ok=True)\n'
            ' with (dist/"RECORD").open("w",newline="") as handle: csv.writer(handle).writerows(rows)\n'
            ' if os.environ.get("FIXTURE_BAD_INSTALL"): (target/"agent/autocompact.py").write_text("wrong bytes")\n'
            ' if os.environ.get("FIXTURE_INSTALLER_INCOMPLETE"): shutil.rmtree(target/"templates",ignore_errors=True)\n'
            ' if os.environ.get("FIXTURE_INSTALLER_WIPE_META"):\n'
            '  shutil.rmtree(target.parent/"nanobot_ai-0.3.5.dist-info",ignore_errors=True); raise SystemExit(31)\n'
            ' if os.environ.get("FIXTURE_INSTALLER_PARTIAL"):\n'
            '  shutil.rmtree(target/"templates",ignore_errors=True); raise SystemExit(31)\n'
            ' if os.environ.get("FIXTURE_INSTALLER_SIGTERM"):\n'
            '  os.kill(os.getppid(),signal.SIGTERM); time.sleep(3); raise SystemExit(0)\n'
            ' if os.environ.get("FIXTURE_INSTALLER_SIGTERM_STORM"):\n'
            '  pid=os.getppid()\n'
            '  for _ in range(40):\n'
            '   try: os.kill(pid,signal.SIGTERM)\n'
            '   except OSError: break\n'
            '   time.sleep(0.01)\n'
            '  raise SystemExit(0)\n'
            'else: raise SystemExit("unexpected installer action")\n')
        uv.chmod(0o755)
        self.log=self.root / "installer.log"
        self.env=os.environ.copy();self.env.update(HOME=str(home),NANOBOT_WORKSPACE=str(self.workspace),NANOBOT_VENV=str(self.venv),
            NANOBOT_CONFIG_DIR=str(self.config.parent),NANOBOT_CONFIG=str(self.config),NANOBOT_CONFIG_TEMPLATE=str(self.template),
            NANOBOT_SOURCE_ARCHIVE=str(ARCHIVE),NANOBOT_CACHE_POLICY_PATCH=str(self.patches[0]),NANOBOT_VOICE_REPLY_PATCH=str(self.patches[1]),
            NANOBOT_TOOL_PATCH=str(self.patches[2]),NANOBOT_IDLE_PROMPT_PATCH=str(self.patches[3]),
            NANOBOT_MISTRAL_PATCH=str(self.patches[4]),
            NANOBOT_SEARCH_ISOLATION=str(self.seam),FIXTURE_SITE=str(self.site),
            FIXTURE_VENV=str(self.venv),FIXTURE_PYTHON_SHIM=str(self.root / "python-shim"),
            FIXTURE_PRISTINE=str(self.package),FIXTURE_INSTALLER_LOG=str(self.log),PYTHONDONTWRITEBYTECODE="1")
        self.env.pop("FIXTURE_DRIFT_INPUT",None)
        self.env.pop("FIXTURE_INSTALLER_FAIL",None)
        self.env.pop("FIXTURE_BAD_INSTALL",None)
        self.env.pop("FIXTURE_INSTALLER_WIPE_META",None)
        self.env["FIXTURE_VERSION"]="0.3.5"
        self.env.pop("NANOBOT_PROVENANCE_MANIFEST",None)

    def snapshot(self):
        return {str(p.relative_to(self.live)):(p.stat().st_mode,p.read_bytes() if p.is_file() else None)
                for p in [self.live,*self.live.rglob("*")]}

    def run_apply(self,*args, program=APPLY):
        return subprocess.run(["/bin/bash",str(program),*args],env=self.env,capture_output=True,text=True,timeout=30)

    def unchanged_failure(self):
        before=self.snapshot();result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.snapshot(),before)
        self.assertFalse(self.log.exists(),"installer was invoked before preflight passed")

    def install_once(self):
        # A forced reinstall establishes a stamped, pinned base for patch-only tests.
        result=self.run_apply("--reinstall")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(len(self.log.read_text().splitlines()),1)
        return {rel:(self.site/"nanobot"/rel).read_bytes() for rel in MANAGED}

    def patch_only_unchanged_failure(self):
        before=self.snapshot();result=self.run_apply("--patch-only")
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.snapshot(),before)
        self.assertEqual(len(self.log.read_text().splitlines()),1)

    def expected(self):
        target=self.root / "expected";shutil.copytree(self.package,target / "nanobot")
        for p in self.patches:
            subprocess.run(["git","apply","--check",str(p)],cwd=target,check=True,capture_output=True)
            subprocess.run(["git","apply",str(p)],cwd=target,check=True,capture_output=True)
        shutil.copyfile(self.seam,target / "nanobot/agent/tools/search_isolation.py")
        expected = {rel:(target/"nanobot"/rel).read_bytes() for rel in MANAGED}
        gnu = self.root / "gnu-expected"
        shutil.copytree(self.package, gnu / "nanobot")
        for p in self.patches:
            result = subprocess.run(["patch", "--batch", "--fuzz=0", "-p1", "-i", str(p)], cwd=gnu,
                                    check=True, capture_output=True, text=True)
            self.assertNotIn("offset", result.stdout + result.stderr)
            self.assertNotIn("fuzz", result.stdout + result.stderr)
        shutil.copyfile(self.seam, gnu / "nanobot/agent/tools/search_isolation.py")
        self.assertEqual(expected, {rel:(gnu/"nanobot"/rel).read_bytes() for rel in MANAGED})
        return expected

    def test_manifest_symlink_fails_before_all_mutation(self):
        destination = self.root / "manifest-target"
        self.stamp.rename(destination)
        self.stamp.symlink_to(destination)
        before = destination.read_bytes()
        self.unchanged_failure()
        self.assertEqual(destination.read_bytes(), before)

    def test_absent_workspace_and_config_remain_absent_on_late_failure(self):
        self.env["NANOBOT_WORKSPACE"] = str(self.live / "absent-workspace")
        self.env["NANOBOT_VENV"] = str(self.live / "absent-workspace/.venv")
        self.env["NANOBOT_CONFIG"] = str(self.live / "absent-config/config.json")
        self.patches[-1].write_text("corrupt final patch\n")
        self.unchanged_failure()

    def test_late_patch_failure_is_before_all_mutation(self):
        self.patches[-1].write_text("corrupt final patch\n");self.unchanged_failure()

    def test_missing_patch_and_bad_seam_are_before_all_mutation(self):
        self.env["NANOBOT_VOICE_REPLY_PATCH"]=str(self.inputs/"absent");self.unchanged_failure()
        self.env["NANOBOT_VOICE_REPLY_PATCH"]=str(self.patches[1]);self.seam.write_text("def invalid(:\n");self.unchanged_failure()

    def test_bad_current_template_and_managed_shape_are_before_all_mutation(self):
        original=self.config.read_bytes()
        for bad in (b"invalid",b"[]",b'{"x":NaN}',b'{"x":1e999}',b'{"x":1,"x":2}',b'{"agents":true}',b'{"agents":{"defaults":{"modelPreset":"absent"}}}'):
            self.config.write_bytes(bad);self.unchanged_failure()
        self.config.write_bytes(original)
        self.template.write_text("[]");self.unchanged_failure()

    def test_bad_artifact_and_path_are_before_all_mutation(self):
        bad=self.root / "wrong.tar.gz";bad.write_bytes(b"not the pinned artifact")
        for name in (bad,self.root / "missing",self.root):
            self.env["NANOBOT_SOURCE_ARCHIVE"]=str(name);self.unchanged_failure()

    def test_input_drift_at_gate_is_before_all_mutation(self):
        self.env["FIXTURE_DRIFT_INPUT"]=str(self.patches[0]);self.unchanged_failure()

    def test_success_matches_staged_bytes_and_preserves_private_native_state(self):
        expected=self.expected();result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        for rel,data in expected.items():self.assertEqual((self.site/"nanobot"/rel).read_bytes(),data)
        config=json.loads(self.config.read_text());self.assertEqual(config["agents"]["defaults"]["modelPreset"],"chosen")
        self.assertEqual(config["modelPresets"]["chosen"],dict(model="user-model",provider="user-provider"))
        self.assertEqual(config["providers"]["selected"],dict(apiKey="private-fixture",apiBase="${PRIVATE_ENDPOINT}"))
        self.assertEqual(config["channels"]["telegram"]["token"],"private-fixture-token")
        self.assertEqual(config["unknownNative"],dict(pairing="fixture"))
        self.assertEqual(config["agents"]["defaults"]["idleCompactAfterMinutes"],0)
        for name,data in self.native.items():self.assertEqual((self.workspace/name).read_bytes(),data)
        self.assertFalse(self.log.exists(),"a pristine pinned base must not be reinstalled")
        self.assertEqual(self.config.stat().st_mode&0o777,0o600)
        self.assertEqual(self.config.parent.stat().st_mode&0o777,0o700)

    def test_byte_drift_is_repaired_despite_stamp_and_markers(self):
        self.assertEqual(self.run_apply().returncode,0)
        p=self.site/"nanobot/agent/autocompact.py";expected=p.read_bytes();p.write_bytes(expected+b"\n# deliberate payload drift\n")
        result=self.run_apply();self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(p.read_bytes(),expected)
        self.assertFalse(self.log.exists(),"managed drift is repaired in place")

    def test_stale_stamp_does_not_force_installer_when_bytes_match(self):
        self.assertEqual(self.run_apply().returncode,0)
        self.stamp.write_text("stale stamp")
        self.assertEqual(self.run_apply().returncode,0)
        self.assertFalse(self.log.exists(),"stamp refresh alone must not reinstall")
        self.assertEqual(json.loads(self.stamp.read_text())["format"],"nanobot-seams.v1")

    def test_stamp_names_the_in_place_mode_and_check_reports_it(self):
        result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        data=json.loads(self.stamp.read_text())
        self.assertEqual(data["mode"],"in-place")
        self.assertTrue(data["applied"])
        self.assertEqual(data["series"],{"patches":len(self.patches),"seam":"agent/tools/search_isolation.py"})
        check=self.run_apply("--check")
        self.assertEqual(check.returncode,0,check.stderr)
        self.assertIn("mode: in-place",check.stdout)

    def test_reinstall_stamp_records_install_mode_and_check_rejects_unrecorded_mode(self):
        result=self.run_apply("--reinstall")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        data=json.loads(self.stamp.read_text())
        self.assertEqual(data["mode"],"install")
        self.assertTrue(data["applied"])
        self.assertIn("mode: install",self.run_apply("--check").stdout)
        for field in ("mode","series","applied"):
            broken=dict(data);broken.pop(field)
            self.stamp.write_text(json.dumps(broken))
            refused=self.run_apply("--check")
            self.assertNotEqual(refused.returncode,0,refused.stdout+refused.stderr)
        consistent=dict(data,mode="verified")
        self.stamp.write_text(json.dumps(consistent))
        refused=self.run_apply("--check")
        self.assertNotEqual(refused.returncode,0,refused.stdout+refused.stderr)

    def test_missing_base_file_is_repaired_when_managed_bytes_match(self):
        self.install_once()
        victim=self.site/"nanobot/templates/agent/platform_policy.md"
        self.assertTrue(victim.is_file())
        victim.unlink()
        result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertTrue(victim.is_file(),"a plain run must repair drift outside the managed files")
        self.assertEqual(len(self.log.read_text().splitlines()),2)
        self.assertEqual(json.loads(self.stamp.read_text())["mode"],"install")

    def test_unrepairable_drift_never_writes_a_stamp(self):
        self.install_once()
        victim=self.site/"nanobot/templates/agent/platform_policy.md";victim.unlink()
        stamp=self.stamp.read_bytes()
        self.env["FIXTURE_INSTALLER_INCOMPLETE"]="1"
        result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.stamp.read_bytes(),stamp)

    def test_reinstall_forces_the_installer_on_a_fully_matched_tree(self):
        self.install_once()
        result=self.run_apply("--reinstall")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(len(self.log.read_text().splitlines()),2)
        self.assertEqual(json.loads(self.stamp.read_text())["mode"],"install")

    def test_no_virtual_environment_is_provisioned_before_installing(self):
        shutil.rmtree(self.venv)
        expected=self.expected();result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("venv",self.log.read_text().splitlines()[0])
        self.assertEqual({rel:(self.site/"nanobot"/rel).read_bytes() for rel in MANAGED},expected)

    def test_installer_failure_restores_package_and_distribution_metadata(self):
        shutil.rmtree(self.site/"nanobot")
        before=self.snapshot()
        self.env["FIXTURE_INSTALLER_WIPE_META"]="1"
        result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.snapshot(),before)
        self.assertTrue((self.site/"nanobot_ai-0.3.5.dist-info/RECORD").is_file())

    def test_check_refuses_a_stamp_without_a_usable_base_inventory(self):
        self.install_once()
        data=json.loads(self.stamp.read_text())
        for broken in ({k:v for k,v in data.items() if k!="base"},dict(data,base=None),
                       dict(data,base={"files":"997","digest":data["base"]["digest"]})):
            self.stamp.write_text(json.dumps(broken))
            result=self.run_apply("--check")
            self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
            self.assertIn("inventory",result.stderr)

    def test_rollback_failure_does_not_mask_the_original_error(self):
        self.env["FIXTURE_INSTALLER_PARTIAL"]="1"
        mode=self.site.stat().st_mode&0o777
        self.site.chmod(0o500)
        try:result=self.run_apply("--reinstall")
        finally:self.site.chmod(mode)
        self.assertNotEqual(result.returncode,0)
        self.assertIn("rollback failed",result.stderr,"a failed rollback must be reported separately")
        self.assertIn("nanobot-apply: failed:",result.stderr,"the original error must survive the rollback failure")

    def test_managed_set_is_derived_from_the_configured_patches(self):
        # Swap one configured member for a patch that touches a file no tuple
        # mentions: the managed set has to follow the series by construction, so a
        # lane that changes the series cannot silently unmanage another lane's file.
        target="agent/context.py"
        original=(self.package/target).read_text()
        lines=original.splitlines(keepends=True)
        custom=self.inputs / "custom-series.patch"
        custom.write_text("".join(difflib.unified_diff(
            lines,lines[:2]+["# extra series member\n"]+lines[2:],
            fromfile="a/nanobot/"+target,tofile="b/nanobot/"+target,n=3)))
        self.patches[0]=custom
        self.env["NANOBOT_CACHE_POLICY_PATCH"]=str(custom)
        result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        targets=set()
        for patch in self.patches:
            for line in patch.read_text().splitlines():
                if line.startswith("+++ "):
                    targets.add(line[4:].strip()[len("b/nanobot/"):])
        targets.add("agent/tools/search_isolation.py")
        self.assertEqual(set(json.loads(self.stamp.read_text())["files"]),targets)
        self.assertIn(target,targets)

    def test_unmanaged_modification_is_refused_not_reverted(self):
        self.install_once()
        victim=self.site/"nanobot/__init__.py"
        payload=victim.read_bytes()+b"\n# owner's own change\n"
        victim.write_bytes(payload)
        result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("__init__.py",result.stderr)
        self.assertIn("no configured patch",result.stderr)
        self.assertEqual(victim.read_bytes(),payload)
        self.assertEqual(len(self.log.read_text().splitlines()),1)

    def test_unknown_extra_file_is_refused_not_removed(self):
        self.install_once()
        extra=self.site/"nanobot/agent/leftover_note.py"
        extra.write_text("owner payload\n")
        result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("leftover_note.py",result.stderr)
        self.assertTrue(extra.is_file())
        self.assertEqual(len(self.log.read_text().splitlines()),1)

    def test_reinstall_does_not_override_unmanaged_drift(self):
        self.install_once()
        extra=self.site/"nanobot/agent/leftover_note.py";extra.write_text("owner payload\n")
        result=self.run_apply("--reinstall")
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertTrue(extra.is_file())
        self.assertEqual(len(self.log.read_text().splitlines()),1)

    def test_missing_record_still_refuses_an_unexplained_modification(self):
        # Losing RECORD must not license an overwrite: with no entries to compare
        # against, the unpacked pinned release becomes the reference, and a file that
        # disagrees with it is named and left alone instead of repaired away.
        self.install_once()
        shutil.rmtree(self.site/"nanobot_ai-0.3.5.dist-info")
        victim=self.site/"nanobot/__init__.py"
        payload=victim.read_bytes()+b"\n# owner's own change\n"
        victim.write_bytes(payload)
        log_before=self.log.read_text()
        result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("__init__.py",result.stderr)
        self.assertEqual(victim.read_bytes(),payload)
        self.assertEqual(self.log.read_text(),log_before,"the installer must not run")

    def test_missing_record_with_a_matching_tree_is_still_repaired(self):
        # Metadata absence is damage the pinned release restores. Nothing present
        # disagrees with the release, so this repair is allowed to proceed.
        self.install_once()
        shutil.rmtree(self.site/"nanobot_ai-0.3.5.dist-info")
        result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertTrue((self.site/"nanobot_ai-0.3.5.dist-info/RECORD").is_file())
        self.assertEqual(len(self.log.read_text().splitlines()),2)

    def test_sigterm_during_install_rolls_back_and_stamps_nothing(self):
        # SIGTERM ends CPython without raising, so the journal would never unwind.
        self.env["FIXTURE_INSTALLER_SIGTERM"]="1"
        before=self.snapshot();stamp_before=self.stamp.read_bytes()
        result=self.run_apply("--reinstall")
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(result.returncode,143,result.stdout+result.stderr)
        self.assertIn("terminated by signal 15",result.stderr)
        self.assertIn("rolling back package files",result.stderr)
        self.assertIn("package files and config rolled back",result.stderr)
        self.assertLess(result.stderr.index("rolling back package files"),
                        result.stderr.index("package files and config rolled back"),
                        "success must be claimed only after the rollback ran")
        self.assertEqual(self.snapshot(),before,"a terminated apply must leave the tree as it found it")
        self.assertEqual(self.stamp.read_bytes(),stamp_before)

    def test_a_second_sigterm_cannot_interrupt_the_rollback(self):
        # A repeated signal used to raise again inside restore() and leave a partial
        # rollback behind; after the first one, further signals must be ignored.
        self.env["FIXTURE_INSTALLER_SIGTERM_STORM"]="1"
        before=self.snapshot();stamp_before=self.stamp.read_bytes()
        result=self.run_apply("--reinstall")
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.snapshot(),before,"a repeated signal must not leave a partial restore")
        self.assertEqual(self.stamp.read_bytes(),stamp_before)

    def test_a_change_after_preflight_is_refused_before_the_installer(self):
        # The tree is read, then read again immediately before uv runs. A file that
        # appears in that window is named and left alone, and the installer is never
        # started, so nothing is overwritten or discovered half-way through.
        self.install_once()
        log_before=self.log.read_text()
        extra=self.site/"nanobot/agent/late_note.py"
        env=dict(self.env);env["PYTHONUNBUFFERED"]="1"
        child=subprocess.Popen(["/bin/bash",str(APPLY),"--reinstall"],env=env,
                               stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            for line in child.stdout:
                if "preflight passed" in line:
                    break
            extra.write_text("owner payload\n")
        finally:
            out,err=child.communicate(timeout=30)
        self.assertNotEqual(child.returncode,0,out+err)
        self.assertIn("late_note.py",err)
        self.assertTrue(extra.is_file())
        self.assertEqual(extra.read_text(),"owner payload\n")
        self.assertEqual(self.log.read_text(),log_before,"the installer must not run")

    def asserted_calls(self):
        calls=[json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(calls),1)
        self.assertIn("nanobot-ai==0.3.5",calls[0])
        self.assertIn("python-telegram-bot[socks,webhooks]>=22.6,<23.0",calls[0])
        self.assertIn("python-socks[asyncio]>=2.8,<3.0",calls[0])
        self.assertNotIn("--upgrade",calls[0],"a pinned repair must not upgrade the dependency graph")
        return calls

    def test_installer_failure_fails_loud_after_gate(self):
        shutil.rmtree(self.site/"nanobot")
        self.env["FIXTURE_INSTALLER_FAIL"]="1";before=self.snapshot();result=self.run_apply()
        self.assertNotEqual(result.returncode,0)
        self.assertTrue(self.log.exists());self.assertEqual(self.snapshot(),before)

    def test_wrong_installed_bytes_fail_before_stamp_or_config_publish(self):
        shutil.rmtree(self.site/"nanobot")
        self.env["FIXTURE_BAD_INSTALL"]="1";config=self.config.read_bytes();stamp=self.stamp.read_bytes()
        before=self.snapshot();result=self.run_apply();self.assertNotEqual(result.returncode,0)
        self.assertEqual(self.config.read_bytes(),config);self.assertEqual(self.stamp.read_bytes(),stamp)
        self.assertEqual(self.snapshot(),before)

    def test_missing_base_is_installed_with_pinned_arguments_and_no_upgrade(self):
        shutil.rmtree(self.site/"nanobot")
        expected=self.expected();result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.asserted_calls()
        self.assertEqual({rel:(self.site/"nanobot"/rel).read_bytes() for rel in MANAGED},expected)

    def test_missing_distribution_metadata_is_repaired_by_installer(self):
        self.env["FIXTURE_VERSION"]="";self.dist.unlink()
        expected=self.expected();result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.asserted_calls()
        self.assertEqual({rel:(self.site/"nanobot"/rel).read_bytes() for rel in MANAGED},expected)

    def test_reinstall_flag_forces_pinned_install_over_pristine_base(self):
        expected=self.expected();result=self.run_apply("--reinstall")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.asserted_calls()
        self.assertEqual({rel:(self.site/"nanobot"/rel).read_bytes() for rel in MANAGED},expected)

    def test_incomplete_install_is_rejected_and_package_tree_restored(self):
        shutil.rmtree(self.site/"nanobot")
        self.env["FIXTURE_INSTALLER_INCOMPLETE"]="1"
        before=self.snapshot();stamp=self.stamp.read_bytes()
        result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("complete pinned file set",result.stderr)
        self.assertEqual(self.stamp.read_bytes(),stamp)
        self.assertEqual(self.snapshot(),before)

    def test_partial_install_failure_restores_package_tree(self):
        shutil.rmtree(self.site/"nanobot")
        self.env["FIXTURE_INSTALLER_PARTIAL"]="1"
        before=self.snapshot();result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.snapshot(),before)

    def test_help_unknown_arguments_and_health_are_read_only(self):
        before=self.snapshot()
        for program in (APPLY,HEALTH):
            for flag,code in (("--help",0),("--unknown",2)):
                result=self.run_apply(flag,program=program);self.assertEqual(result.returncode,code,result.stderr)
        self.assertEqual(self.snapshot(),before);self.assertFalse(self.log.exists())
        self.assertEqual(self.run_apply("--reinstall").returncode,0)
        before=self.snapshot();calls=self.log.read_bytes()
        self.env["NANOBOT_SOURCE_ARCHIVE"]=str(self.root/"absent")
        result=self.run_apply(program=HEALTH);self.assertEqual(result.returncode,0,result.stderr)
        self.assertNotIn("private-fixture",result.stdout+result.stderr)
        self.assertEqual(self.snapshot(),before);self.assertEqual(self.log.read_bytes(),calls)
        for rel in ("agent/tools/registry.py", "providers/base.py"):
            p=self.site/"nanobot"/rel;original=p.read_bytes();p.write_bytes(original+b"\n# drift\n")
            before=self.snapshot();self.assertNotEqual(self.run_apply(program=HEALTH).returncode,0)
            self.assertEqual(self.snapshot(),before);self.assertEqual(self.log.read_bytes(),calls)
            p.write_bytes(original)

    def test_check_reports_incomplete_package_before_manifest_staleness(self):
        self.install_once()
        (self.site/"nanobot/templates/AGENTS.md").unlink()
        self.seam.write_text(self.seam.read_text()+"\n# stale inputs\n")
        before=self.snapshot();result=self.run_apply("--check")
        self.assertNotEqual(result.returncode,0)
        self.assertIn("incomplete or drifted",result.stderr)
        self.assertNotIn("stale or invalid managed manifest",result.stderr)
        self.assertEqual(self.snapshot(),before)

    def test_patch_only_adopts_new_series_without_installer(self):
        self.install_once()
        self.seam.write_text(self.seam.read_text()+"\n# patch-only fixture\n")
        expected=self.expected();result=self.run_apply("--patch-only")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        for rel,data in expected.items():self.assertEqual((self.site/"nanobot"/rel).read_bytes(),data)
        self.assertEqual(len(self.log.read_text().splitlines()),1)
        self.assertEqual(json.loads(self.stamp.read_text())["files"],
                         {rel:hashlib.sha256(data).hexdigest() for rel,data in expected.items()})
        for name,data in self.native.items():self.assertEqual((self.workspace/name).read_bytes(),data)
        config=json.loads(self.config.read_text())
        self.assertEqual(config["providers"]["selected"],dict(apiKey="private-fixture",apiBase="${PRIVATE_ENDPOINT}"))
        self.assertEqual(self.config.stat().st_mode&0o777,0o600)

    def test_patch_only_requires_existing_manifest(self):
        self.install_once();self.stamp.unlink();self.patch_only_unchanged_failure()

    def test_patch_only_rejects_invalid_manifest(self):
        self.install_once()
        for bad in ("not json","[]",'{"format":"nanobot-seams.v1","version":"0.3.5","files":{}}'):
            self.stamp.write_text(bad);self.patch_only_unchanged_failure()

    def test_patch_only_refuses_unknown_nonmanaged_drift(self):
        self.install_once()
        p=self.site/"nanobot/__init__.py";p.write_bytes(p.read_bytes()+b"\n# unknown drift\n")
        self.patch_only_unchanged_failure()

    def test_patch_only_refuses_unknown_extra_file(self):
        self.install_once()
        (self.site/"nanobot/agent/unknown_module.py").write_text("payload\n")
        self.patch_only_unchanged_failure()

    def test_patch_only_refuses_recorded_file_that_is_missing(self):
        self.install_once()
        (self.site/"nanobot/__init__.py").unlink()
        self.patch_only_unchanged_failure()

    def test_patch_only_refuses_file_present_but_absent_from_record(self):
        self.install_once()
        record=self.site/"nanobot_ai-0.3.5.dist-info/RECORD"
        record.write_text("".join(line for line in record.read_text().splitlines(keepends=True)
                                  if not line.startswith("nanobot/__init__.py,")))
        self.patch_only_unchanged_failure()

    def test_missing_distribution_record_forces_reinstall(self):
        self.install_once()
        shutil.rmtree(self.site/"nanobot_ai-0.3.5.dist-info")
        self.assertEqual(self.run_apply().returncode,0)
        self.assertIn("nanobot-ai==0.3.5",self.log.read_text())

    def test_patch_only_refuses_managed_drift_vs_previous_manifest(self):
        self.install_once()
        p=self.site/"nanobot/agent/autocompact.py";p.write_bytes(p.read_bytes()+b"\n# managed drift\n")
        self.seam.write_text(self.seam.read_text()+"\n# patch-only fixture\n")
        self.patch_only_unchanged_failure()

    def test_patch_only_refuses_version_mismatch(self):
        self.install_once();self.env["FIXTURE_VERSION"]="0.3.6";self.patch_only_unchanged_failure()

    def test_patch_only_input_drift_at_gate_is_before_mutation(self):
        self.install_once();self.env["FIXTURE_DRIFT_INPUT"]=str(self.seam);self.patch_only_unchanged_failure()

    def test_patch_only_allows_bounded_bytecode(self):
        self.install_once()
        cache=self.site/"nanobot/agent/__pycache__";cache.mkdir()
        (cache/"loop.cpython-313.pyc").write_bytes(b"bytecode")
        self.seam.write_text(self.seam.read_text()+"\n# patch-only fixture\n")
        expected=self.expected();result=self.run_apply("--patch-only")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        for rel,data in expected.items():self.assertEqual((self.site/"nanobot"/rel).read_bytes(),data)
        self.assertEqual(len(self.log.read_text().splitlines()),1)

    def test_patch_only_partial_write_rolls_back(self):
        before=self.install_once()
        self.seam.write_text(self.seam.read_text()+"\n# patch-only fixture\n")
        providers=self.site/"nanobot/providers";mode=providers.stat().st_mode&0o777
        providers.chmod(0o555)
        try:result=self.run_apply("--patch-only")
        finally:providers.chmod(mode)
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual({rel:(self.site/"nanobot"/rel).read_bytes() for rel in MANAGED},before)
        self.assertEqual(len(self.log.read_text().splitlines()),1)

    def test_patch_only_idempotent_repeat(self):
        self.install_once();result=self.run_apply("--patch-only")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(len(self.log.read_text().splitlines()),1)
        for name,data in self.native.items():self.assertEqual((self.workspace/name).read_bytes(),data)

    def test_patch_only_failure_restores_config_and_parent_modes(self):
        self.install_once()
        self.config.chmod(0o640);self.config.parent.chmod(0o751)
        before=self.snapshot();mode=self.venv.stat().st_mode&0o777
        self.venv.chmod(0o555)
        try:result=self.run_apply("--patch-only")
        finally:self.venv.chmod(mode)
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(self.config.stat().st_mode&0o777,0o640)
        self.assertEqual(self.config.parent.stat().st_mode&0o777,0o751)
        self.assertEqual(self.snapshot(),before)

    def test_patch_only_bytecode_requires_matching_source(self):
        self.install_once()
        cache=self.site/"nanobot/agent/__pycache__";cache.mkdir()
        (cache/"orphan.cpython-313.pyc").write_bytes(b"orphan")
        self.patch_only_unchanged_failure()
        (cache/"orphan.cpython-313.pyc").unlink()
        (cache/"loop.cpython-313.pyc").write_bytes(b"source backed")
        self.assertEqual(self.run_apply("--patch-only").returncode,0)

    def test_patch_only_accepts_pinned_wheel_assets(self):
        self.install_once()
        asset=self.site/"nanobot/tui/bin/asset.bin";asset.parent.mkdir(parents=True,exist_ok=True)
        asset.write_bytes(b"wheel asset")
        prov=self.root/"provenance.json"
        prov.write_text(json.dumps({"tui/bin/asset.bin":hashlib.sha256(b"wheel asset").hexdigest()}))
        self.env["NANOBOT_PROVENANCE_MANIFEST"]=str(prov)
        result=self.run_apply("--patch-only")
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertEqual(asset.read_bytes(),b"wheel asset")

    def test_patch_only_rejects_unmatched_provenance_digest(self):
        self.install_once()
        asset=self.site/"nanobot/tui/bin/asset.bin";asset.parent.mkdir(parents=True,exist_ok=True)
        asset.write_bytes(b"wheel asset")
        prov=self.root/"provenance.json";prov.write_text(json.dumps({"tui/bin/asset.bin":"0"*64}))
        self.env["NANOBOT_PROVENANCE_MANIFEST"]=str(prov)
        before=self.snapshot();result=self.run_apply("--patch-only")
        self.assertNotEqual(result.returncode,0)
        self.assertEqual(self.snapshot(),before)

    def test_patch_only_rejects_invalid_provenance_manifest(self):
        self.install_once()
        prov=self.root/"provenance.json";prov.write_text('{"x":"nothex"}')
        self.env["NANOBOT_PROVENANCE_MANIFEST"]=str(prov)
        self.patch_only_unchanged_failure()

    def test_patch_only_refuses_unpinned_backup_files(self):
        self.install_once()
        backup=self.site/"nanobot/agent/autocompact.py.orig";backup.write_bytes(b"backup")
        before=self.snapshot();result=self.run_apply("--patch-only")
        self.assertNotEqual(result.returncode,0)
        self.assertIn("agent/autocompact.py.orig",result.stderr)
        self.assertEqual(self.snapshot(),before)

    def test_banned_medium_preset_is_dropped_and_legit_local_preset_kept(self):
        config=json.loads(self.config.read_text())
        config["modelPresets"]["mistral-studio"]=dict(model="mistral-medium-latest",provider="mistral")
        config["modelPresets"]["neuralwatt-glm"]=dict(model="glm-5.2",provider="neuralwatt")
        self.config.write_text(json.dumps(config))
        result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        merged=json.loads(self.config.read_text())
        self.assertNotIn("mistral-studio",merged["modelPresets"])
        self.assertEqual(merged["modelPresets"]["neuralwatt-glm"],dict(model="glm-5.2",provider="neuralwatt"))
        self.assertEqual(merged["agents"]["defaults"]["modelPreset"],"chosen")
        self.assertIn("mistral-studio",result.stderr)
        self.assertIn("mistral-medium-3.5",result.stderr)

    def test_devstral_alias_preset_is_dropped(self):
        config=json.loads(self.config.read_text())
        config["modelPresets"]["dev"]=dict(model="devstral-latest",provider="mistral")
        self.config.write_text(json.dumps(config))
        result=self.run_apply()
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        merged=json.loads(self.config.read_text())
        self.assertNotIn("dev",merged["modelPresets"])
        self.assertIn("'dev'",result.stderr)

    def test_refused_default_preset_fails_loud_and_publishes_nothing(self):
        config=json.loads(self.config.read_text())
        config["modelPresets"]["mistral-medium"]=dict(model="mistral-medium-latest",provider="mistral")
        config["agents"]["defaults"]["modelPreset"]="mistral-medium"
        self.config.write_text(json.dumps(config))
        before=self.snapshot();result=self.run_apply()
        self.assertNotEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn("refused",(result.stderr or "").lower())
        self.assertEqual(self.snapshot(),before)

if __name__ == "__main__":unittest.main()
