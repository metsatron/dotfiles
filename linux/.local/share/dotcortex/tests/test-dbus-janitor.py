#!/usr/bin/env python3
import importlib.machinery
import importlib.util
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import time
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[3] / "bin/dbus-janitor"
loader = importlib.machinery.SourceFileLoader("dbus_janitor", str(SCRIPT))
janitor = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(janitor)


def fact(**changes):
    base = dict(argv=["dbus-daemon", "--syslog", "--fork", "--session"], ppid=1, age=7200,
                paths={"/tmp/dbus-x"}, attached=set(), unseen_peers=0, referrers=set(), recorded=False)
    base.update(changes)
    return base


class Rules(unittest.TestCase):
    def test_a_lonely_forked_bus_is_an_orphan(self):
        self.assertEqual(janitor.reasons_to_keep(fact(), 3600), [])

    def test_every_sign_of_use_keeps_it(self):
        for change in (dict(attached={99}), dict(referrers={99}), dict(recorded=True),
                       dict(unseen_peers=1), dict(ppid=500), dict(age=60), dict(paths=set()),
                       dict(argv=["dbus-daemon", "--session", "--nofork"]),
                       dict(argv=["dbus-daemon", "--system", "--fork"]),
                       dict(argv=["dbus-daemon", "--syslog-only", "--fork", "--session"], unseen_peers=1)):
            self.assertTrue(janitor.reasons_to_keep(fact(**change), 3600), change)


@unittest.skipUnless(shutil.which("dbus-daemon") and shutil.which("ss"), "needs dbus-daemon and ss")
class LiveBus(unittest.TestCase):
    """A bus this test starts itself; nothing else is ever considered."""

    def setUp(self):
        out = subprocess.run(["dbus-daemon", "--session", "--fork", "--print-address=1", "--print-pid=1"],
                             capture_output=True, text=True, timeout=30, check=True).stdout.split()
        self.address, self.pid = out[0], int(out[1])
        self.addCleanup(self.stop)
        time.sleep(0.3)

    def stop(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except OSError:
            pass
        if "abstract=" not in self.address:   # a killed bus leaves its socket file in /tmp
            for path in janitor.address_paths(self.address):
                pathlib.Path(path).unlink(missing_ok=True)

    def why(self):
        facts = janitor.collect(only=self.pid)
        self.assertEqual(len(facts), 1)
        return janitor.reasons_to_keep(facts[0], 0)

    def test_a_connected_client_keeps_the_bus_and_leaving_frees_it(self):
        path = next(iter(janitor.address_paths(self.address)))
        name = "\0" + path if "abstract=" in self.address else path
        holder = subprocess.Popen(["python3", "-c",
                                   "import socket,sys,time;s=socket.socket(socket.AF_UNIX);"
                                   "s.connect(sys.argv[1].replace('@','\\0',1));print(1,flush=True);time.sleep(60)",
                                   name.replace("\0", "@")], stdout=subprocess.PIPE)
        try:
            holder.stdout.readline()
            time.sleep(0.3)
            self.assertIn("process-attached", self.why())
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()
        time.sleep(0.3)
        self.assertNotIn("process-attached", self.why())


if __name__ == "__main__":
    unittest.main()
