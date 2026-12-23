#!/usr/bin/env python3
"""Sign-in, program launchers and supervision of the five Caddy web apps (R-0396, R-0422).

The verifier takes the addresses it accepts from one list, which caddy-serve writes from Caddy's
own registry. These tests give it a scratch list, a scratch state folder and a scratch socket.
They use a test password, never the operator's, and stop only the processes they start.
"""

from __future__ import annotations

import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import quote

import bcrypt

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
AUTHD = REPO_ROOT / "all/.local/bin/caddy-terminal-authd"
CODIUM_SERVE = REPO_ROOT / "all/.local/bin/caddy-vscodium-web-serve"
EMACS_SERVE = REPO_ROOT / "all/.local/bin/caddy-emacs-broadway-serve"
CRON_APPLY = REPO_ROOT / "linux/.local/bin/caddy-terminal-cron-apply"

PASSWORD = "scratch-only-password"
HOST = "https://kikin-kushi.example.test"
APPS = {
    "terminal": ("Terminal", 7682),
    "ghosttty": ("GhostTTY", 7686),
    "ghosttty-nvim": ("Neovim", 7683),
    "vscodium-web": ("VSCodium", 8789),
    "emacs": ("Emacs", 7685),
}


def http(sock_path, method, target, body=b"", **headers):
    """One HTTP/1.0 request over a unix socket: status, headers, body."""
    lines = [f"{method} {target} HTTP/1.0", "Host: localhost", f"Content-Length: {len(body)}"]
    lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items() if value is not None]
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(10)
        client.connect(str(sock_path))
        client.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        data = b""
        while chunk := client.recv(65536):
            data += chunk
    head, _, payload = data.partition(b"\r\n\r\n")
    rows = head.decode().split("\r\n")
    return int(rows[0].split()[1]), dict(r.lower().split(": ", 1) for r in rows[1:]), payload.decode()


class FakeProgram:
    """A unix-socket HTTP answerer standing in for one app's program."""

    def __init__(self, path):
        self.path = path
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(path))
        self.server.listen(8)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            with client:
                client.recv(4096)
                client.sendall(b"HTTP/1.0 200 OK\r\n\r\nx")

    def close(self):
        self.server.shutdown(socket.SHUT_RDWR)
        self.server.close()
        self.path.unlink()


class SignIn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="caddy-signin-")
        self.addCleanup(tmp.cleanup)
        self.state = pathlib.Path(tmp.name)
        hashed = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
        (self.state / "terminal-auth").write_text("basic_auth {\n\tmetsatron %s\n}\n" % hashed)
        self.list = self.state / "apps.json"
        self.write_list()
        self.start()

    def write_list(self, **changes):
        apps = {ident: {"name": name, "origin": f"{HOST}:{port}", "program": f"unix/{self.state}/{ident}.sock"}
                for ident, (name, port) in APPS.items()}
        for ident, change in changes.items():
            apps[ident.replace("_", "-")].update(change)
        self.list.write_text(json.dumps({"schema": "helmcortex.caddy-signin.v1", "apps": apps}))
        self.list.chmod(0o600)

    def start(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CADDY_TERMINAL")}
        self.log = open(self.state / "authd.log", "w+")
        self.addCleanup(self.log.close)
        process = subprocess.Popen([sys.executable, str(AUTHD)], start_new_session=True, stderr=self.log,
                                   env={**env, "CADDY_TERMINAL_STATE": str(self.state),
                                        "CADDY_TERMINAL_AUTHD_MAX_FAILURES": "3"})

        def stop():
            process.terminate()
            process.wait(timeout=10)

        self.addCleanup(stop)
        self.sock = self.state / "authd.sock"
        deadline = time.time() + 15
        while not self.sock.exists():
            self.assertLess(time.time(), deadline, "the verifier did not start")
            time.sleep(0.05)
        time.sleep(0.1)

    def login(self, origin, app=None, password=PASSWORD):
        return http(self.sock, "POST", "/login", b"password=" + quote(password).encode(),
                    Origin=origin, X_Caddy_App=app)

    def test_every_app_signs_in_from_its_own_address(self):
        for ident, (_, port) in APPS.items():
            with self.subTest(app=ident):
                status, headers, _ = self.login(f"{HOST}:{port}", ident)
                self.assertEqual((status, headers.get("location")), (303, "/"))
                for part in ("secure", "httponly", "samesite=none", "partitioned"):
                    self.assertIn(part, headers["set-cookie"])

    def test_wrong_missing_and_lookalike_addresses_are_refused(self):
        bad = [None, "null", "", "*", HOST, HOST + ":1996", HOST + ":7684", HOST + ":76820", HOST + ":7682/",
               HOST + ":7682.evil.example", "http://kikin-kushi.example.test:7682",
               "https://kikin-kushi.example.test.evil.example:7682", "https://evil-kikin-kushi.example.test:7682",
               "https://KIKIN-KUSHI.example.test:7682", f"{HOST}:7682 {HOST}:7683", "https://other.example.test:7682"]
        for app in ("terminal", None):
            for origin in bad:
                with self.subTest(app=app, origin=origin):
                    status, headers, body = self.login(origin, app)
                    self.assertEqual((status, body), (403, "bad origin\n"))
                    self.assertNotIn("set-cookie", headers)
        # None of those refusals may count towards the lockout.
        self.assertEqual(self.login(f"{HOST}:7682", "terminal")[0], 303)

    def test_one_apps_page_cannot_sign_in_at_another_apps_door(self):
        self.assertEqual(self.login(f"{HOST}:8789", "terminal")[0], 403)
        self.assertEqual(self.login(f"{HOST}:7682", "no-such-app")[0], 403)

    def test_the_list_is_read_again_without_a_restart(self):
        self.write_list(emacs={"origin": HOST + ":9999"})
        self.assertEqual(self.login(HOST + ":7685", "emacs")[0], 403)
        self.assertEqual(self.login(HOST + ":9999", "emacs")[0], 303)

    def test_an_absent_or_unsafe_list_refuses_everyone(self):
        good = self.list.read_text()

        def missing():
            self.list.unlink()

        def garbage():
            self.list.write_text("{")

        def writable_by_others():
            self.list.write_text(good)
            self.list.chmod(0o666)

        def link():
            self.list.unlink()
            real = self.state / "elsewhere.json"
            real.write_text(good)
            real.chmod(0o600)
            self.list.symlink_to(real)

        for damage in (missing, garbage, writable_by_others, link):
            with self.subTest(damage=damage.__name__):
                damage()
                for app in ("terminal", None):
                    self.assertEqual(self.login(HOST + ":7682", app)[0], 403)
        self.list.unlink()
        for origin in ("null", "*", "http://plain.example.test:7682", HOST + ":7682/"):
            with self.subTest(listed=origin):
                self.write_list(terminal={"origin": origin})
                self.assertEqual(self.login(origin, "terminal")[0], 403)

    def test_password_check_and_lockout_are_unchanged(self):
        for _ in range(3):
            self.assertEqual(self.login(HOST + ":7683", "ghosttty-nvim", "wrong")[1]["location"], "/login?error")
        self.assertEqual(self.login(HOST + ":7683", "ghosttty-nvim")[0], 429)
        self.log.seek(0)
        self.assertNotIn(PASSWORD, self.log.read())

    def test_the_login_page_keeps_its_own_address_and_names_the_app(self):
        # The Centre frames its apps with referrerPolicy 'no-referrer'. WebKit, the engine of the native
        # Caddy window, hands that policy to the framed page, and its login form then sends
        # "Origin: null" (live refusals of 22 December). The page has to state its own policy.
        for ident, (name, _) in APPS.items():
            with self.subTest(app=ident):
                status, headers, body = http(self.sock, "GET", "/login?auth", X_Caddy_App=ident)
                self.assertEqual((status, headers.get("referrer-policy")), (200, "same-origin"))
                self.assertIn(f"<h1>{name}</h1>", body)
                self.assertIn(f"Open {name}", body)
        self.write_list(emacs={"name": "<script>x</script>"})
        self.assertNotIn("<script>", http(self.sock, "GET", "/login", X_Caddy_App="emacs")[2])

    def test_health_is_that_of_the_named_program(self):
        def health(app):
            return http(self.sock, "GET", "/healthz", X_Caddy_App=app)[0]

        program = FakeProgram(self.state / "ghosttty-nvim.sock")
        self.assertEqual({app: health(app) for app in APPS},
                         {**dict.fromkeys(APPS, 503), "ghosttty-nvim": 200})
        program.close()
        self.assertEqual(health("ghosttty-nvim"), 503)
        self.assertEqual(health("no-such-app"), 503)
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            self.write_list(emacs={"program": f"127.0.0.1:{port}"})

            def answer():
                client, _ = server.accept()
                with client:
                    client.recv(4096)
                    client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

            worker = threading.Thread(target=answer)
            worker.start()
            self.assertEqual(health("emacs"), 200)
            worker.join(5)
        self.write_list(emacs={"program": "192.0.2.1:80"})
        self.assertEqual(health("emacs"), 503, "only a program on this machine is ever asked")


class Launchers(unittest.TestCase):
    """VSCodium and Emacs start from source the way the terminals do."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="caddy-launch-")
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def script(self, name, text):
        path = self.root / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def test_vscodium_binds_only_its_private_socket(self):
        fake = self.script("codium-server", "#!/usr/bin/env python3\n"
                           "import json,os,socket,sys,time\n"
                           f"json.dump(sys.argv[1:],open({str(self.root / 'argv')!r},'w'))\n"
                           "s=socket.socket(socket.AF_UNIX);s.bind(sys.argv[sys.argv.index('--socket-path')+1]);s.listen(1)\n"
                           "time.sleep(.5)\n")
        env = {**os.environ, "CADDY_VSCODIUM_BIN": str(fake), "CADDY_VSCODIUM_STATE": str(self.root / "state")}
        self.assertEqual(subprocess.run([CODIUM_SERVE, "--check"], env=env).returncode, 3)
        run = subprocess.run([CODIUM_SERVE], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        sock = self.root / "state/run/codium.sock"
        self.assertEqual(oct(sock.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(sock.parent.stat().st_mode & 0o777), "0o700")
        argv = json.loads((self.root / "argv").read_text())
        self.assertEqual(argv, ["--socket-path", str(sock), "--without-connection-token",
                                "--accept-server-license-terms", "--telemetry-level", "off"])
        for bad in ("127.0.0.1:8789", "relative.sock"):
            self.assertEqual(subprocess.run([CODIUM_SERVE, "--check"], env={**env, "CADDY_VSCODIUM_SOCKET": bad},
                                            capture_output=True).returncode, 2)

    def emacs_env(self, emacs_text):
        with socket.create_server(("127.0.0.1", 0)) as probe:
            port = probe.getsockname()[1]
        server = self.script("broadwayd", "#!/usr/bin/env python3\n"
                             "import json,os,sys\nfrom http.server import *\n"
                             f"json.dump([os.getpid(),sys.argv[1:]],open({str(self.root / 'server')!r},'w'))\n"
                             "HTTPServer((sys.argv[2],int(sys.argv[4])),SimpleHTTPRequestHandler).serve_forever()\n")
        emacs = self.script("emacs", "#!/usr/bin/env bash\n" + emacs_text)
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        return port, {**env, "CADDY_EMACS_BROADWAYD": str(server), "CADDY_EMACS_BIN": str(emacs),
                      "CADDY_EMACS_PORT": str(port), "CADDY_EMACS_DISPLAY": "64", "CADDY_EMACS_CWD": str(self.root)}

    def test_emacs_draws_on_its_own_loopback_display_and_cleans_up(self):
        out = self.root / "env"
        port, env = self.emacs_env(f"echo $GDK_BACKEND $BROADWAY_DISPLAY $DISPLAY ${{WAYLAND_DISPLAY-none}} $PWD ${{PATH%%:*}} $@ > {out}; echo $GTK_IM_MODULE $GUIX_GTK3_IM_MODULE_FILE > {out}2\n")
        # As in a Guix profile: bin is a link into the package, and the list of input modules lies beside it.
        (self.root / "package/bin").mkdir(parents=True)
        (self.root / "emacs").rename(self.root / "package/bin/emacs")
        (self.root / "profile/lib/gtk-3.0/3.0.0").mkdir(parents=True)
        (self.root / "profile/bin").symlink_to(self.root / "package/bin")
        modules = self.root / "profile/lib/gtk-3.0/3.0.0/immodules-gtk3.cache"
        modules.touch()
        env["CADDY_EMACS_BIN"] = str(self.root / "profile/bin/emacs")
        self.assertEqual(subprocess.run([EMACS_SERVE, "--check"], env=env).returncode, 3)
        run = subprocess.run([EMACS_SERVE], env={**env, "WAYLAND_DISPLAY": "wayland-9"}, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.root / "env2").read_text().split(), ["broadway", str(modules)], "or a phone never shows its keyboard")
        self.assertEqual(out.read_text().split(), ["broadway", ":64", ":64", "none", str(self.root), str(self.root / "profile/bin"), "--maximized"],
                         "its own folder must lead PATH, or Emacs loads another build's files")
        pid, argv = json.loads((self.root / "server").read_text())
        self.assertEqual(argv, ["-a", "127.0.0.1", "-p", str(port), ":64"])
        self.assertFalse(pathlib.Path(f"/proc/{pid}").exists(), "the Broadway server outlived Emacs")

    def test_stopping_the_emacs_launcher_stops_both_programs(self):
        pidfile = self.root / "pid"
        _, env = self.emacs_env(f"echo $$ > {pidfile}; exec sleep 60\n")
        process = subprocess.Popen([EMACS_SERVE], env=env, start_new_session=True)
        deadline = time.time() + 15
        while not (pidfile.exists() and pidfile.read_text().strip()):
            self.assertLess(time.time(), deadline)
            time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=15)
        for pid in (int(pidfile.read_text()), json.loads((self.root / "server").read_text())[0]):
            self.assertFalse(pathlib.Path(f"/proc/{pid}").exists(), f"{pid} was left running")


class Supervision(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="caddy-cron-")
        self.addCleanup(tmp.cleanup)
        self.home = pathlib.Path(tmp.name)
        for name, text in (("crontab", "exit 0"), ("hostname", "echo scratch")):
            (self.home / name).write_text("#!/bin/sh\n" + text + "\n")
            (self.home / name).chmod(0o755)

    def dry(self, *args):
        return subprocess.run([CRON_APPLY, "--host", "scratch", "--dry-run", *args], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.home), "CADDY_TERMINAL_CRON_BIN": str(self.home / "crontab"),
                                   "CADDY_TERMINAL_CRON_HOSTNAME_BIN": str(self.home / "hostname")})

    def test_the_four_new_programs_are_supervised_only_when_asked(self):
        plain, full = self.dry(), self.dry("--apps")
        self.assertEqual((plain.returncode, full.returncode), (0, 0), plain.stderr + full.stderr)
        locks = set()
        for name in ("caddy-ghosttty-serve", "caddy-ghosttty-nvim-serve", "caddy-vscodium-web-serve", "caddy-emacs-broadway-serve"):
            self.assertNotIn(name, plain.stdout)
            rows = [line for line in full.stdout.splitlines() if f"/.local/bin/{name} " in line]
            self.assertEqual([row.split()[0] for row in rows], ["@reboot", "*/2"], name)
            locks |= {word for row in rows for word in row.split() if word.startswith("CADDY_TERMINAL_SUPERVISE_LOCK=")}
        self.assertEqual(len(locks), 4, "each program needs its own lock")
        self.assertLess(set(plain.stdout.splitlines()), set(full.stdout.splitlines()))


if __name__ == "__main__":
    unittest.main()
