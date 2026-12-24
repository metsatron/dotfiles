#!/usr/bin/env python3
#!/usr/bin/env python3

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[5]
COMMON = "all/.local/share/dotcortex/tests/"
HONEY = "all/.local/share/dotcortex/honey-fca-dsh/"
SUITES = [
    COMMON + name + ".py" for name in (
        "test-bunta-ops", "test-claude-approval-bunta-honey", "test-ductor-idle-compact",
        "test-mailcortex-aura-wrapper", "test-mailcortex-channel", "test-mailcortex-core",
        "test-mailcortex-wake-reconcile", "test-mailcortex-xmpp-bridge", "test-offline-compact-mode",
        "test-telegram-agent-host",
    )
] + [HONEY + "boot-proof/test_boot_profile.py", HONEY + "openrc/test_honey_fca_egress.py"]
SUITE_TIMEOUT = 900


def processes_inside(folder: str) -> dict[int, str]:
    marker = os.fsencode(folder)
    found = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        try:
            command = Path("/proc", entry, "cmdline").read_bytes()
            cwd = os.fsencode(os.readlink("/proc/%s/cwd" % entry))
        except OSError:
            continue
        if marker in command or cwd.startswith(marker):
            found[int(entry)] = command.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    return found


def run_suite(suite: str, folder: Path) -> tuple[str, list[str], list[str]]:
    """Return the suite's output, what it left in its TMPDIR and which processes survived it."""
    folder.mkdir()
    log = folder.parent / (folder.name + ".log")
    env = dict(os.environ, TMPDIR=str(folder), PYTHONDONTWRITEBYTECODE="1")
    with log.open("wb") as out:
        child = subprocess.Popen([sys.executable, str(ROOT / suite)], env=env, cwd=folder.parent,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        try:
            child.wait(timeout=SUITE_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    time.sleep(2)   # a fixture's one-second sleeper may still be ending
    survivors = processes_inside(str(folder))
    for pid in survivors:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return (log.read_text(errors="replace"), sorted(p.name for p in folder.iterdir()),
            sorted(survivors.values()))


class SuitesLeaveNothingBehind(unittest.TestCase):
    def test_no_folder_and_no_process_is_left(self) -> None:
        only = [n for n in os.environ.get("SUITES_ONLY", "").split(",") if n]
        suites = [s for s in SUITES if not only or Path(s).stem in only]
        with tempfile.TemporaryDirectory(prefix="suites-") as made:
            base = str(Path(made).resolve())   # /proc reports resolved working folders
            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(lambda pair: run_suite(pair[1], Path(base, "s%d" % pair[0])),
                                        enumerate(suites)))
            for suite, (output, left, survivors) in zip(suites, results):
                with self.subTest(suite=suite):
                    self.assertRegex(output, r"(?m)^Ran \d+ tests? in ", output[-2000:])
                    self.assertEqual(survivors, [], "processes still running")
                    self.assertEqual(left[:8], [], "%d entries left in TMPDIR" % len(left))


if __name__ == "__main__":
    unittest.main()
