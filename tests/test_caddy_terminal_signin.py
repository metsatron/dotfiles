#!/usr/bin/env python3
"""Sign-in, program launchers and supervision of the five Caddy web apps (R-0396, R-0422).

The verifier takes the addresses it accepts from one list, which caddy-serve writes from Caddy's
own registry. These tests give it a scratch list, a scratch state folder and a scratch socket.
They use a test password, never the operator's, and stop only the processes they start.

No test asks the system about a real account. The verifier runs the real libpam, but with a scratch
rule whose only module hands the typed text to a small program here (FakeAccount).
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import pwd
import re
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http import server as http_server
from urllib.parse import quote

import bcrypt

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
AUTHD = REPO_ROOT / "all/.local/bin/caddy-terminal-authd"
CODIUM_SERVE = REPO_ROOT / "all/.local/bin/caddy-vscodium-web-serve"
EMACS_SERVE = REPO_ROOT / "all/.local/bin/caddy-emacs-broadway-serve"
CRON_APPLY = REPO_ROOT / "linux/.local/bin/caddy-terminal-cron-apply"
PASSWD = REPO_ROOT / "all/.local/bin/caddy-terminal-passwd"

PASSWORD = "scratch-only-password"  # stands in for the user password
OWN = "scratch-own-p\u00e4ssword"
CENTRE = "https://caddy-host.example.test:1996"
HOST = "https://caddy-host.example.test"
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
    return int(rows[0].split()[1]), {n.lower(): v for n, v in (r.split(": ", 1) for r in rows[1:])}, payload.decode()


def processes():
    """The command lines of every running process."""
    found = []
    for entry in pathlib.Path("/proc").glob("[0-9]*/cmdline"):
        try:
            found.append(entry.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace"))
        except OSError:
            pass
    return found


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


class FakeAccount:
    """The account database as PAM sees it. `password`, `hang` and `closed` are files, read at each question."""

    PROGRAM = """import os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
given = sys.stdin.buffer.read().rstrip(b'\\0') if os.environ['PAM_TYPE'] == 'auth' else b''
with open(here + '/asked', 'a') as log:
    log.write(os.environ['PAM_TYPE'] + ' ' + os.environ['PAM_USER'] + '\\n')
with open(here + '/parents', 'a') as log:
    log.write(str(os.getppid()) + '\\n')
if os.path.exists(here + '/hang'):
    time.sleep(120)
if os.environ['PAM_TYPE'] == 'account':
    sys.exit(os.path.exists(here + '/closed'))
sys.exit(given != open(here + '/password', 'rb').read())
"""

    def __init__(self, folder, password=PASSWORD):
        self.folder = folder
        folder.mkdir()
        (folder / "program.py").write_text(self.PROGRAM)
        self.set(password)
        module = f"pam_exec.so quiet expose_authtok {sys.executable} {folder}/program.py"
        (folder / "caddy").write_text("".join(
            f"{kind} sufficient {module}\n{kind} required pam_deny.so\n" for kind in ("auth", "account")))

    def set(self, password):
        (self.folder / "password").write_bytes(password.encode())

    def asked(self):
        path = self.folder / "asked"
        return path.read_text().splitlines() if path.exists() else []


class Service(unittest.TestCase):
    """The real verifier on a scratch socket. Holds no tests of its own."""

    LIMITS = {"MAX_FAILURES": "3", "WRONG_SECONDS": "0"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="caddy-signin-")
        self.addCleanup(tmp.cleanup)
        self.state = pathlib.Path(tmp.name)
        self.account = FakeAccount(self.state / "pam")
        self.accounts_file = self.state / "shadow"
        self.accounts_file.touch()
        self.store = self.state / "keyring.json"
        self.list = self.state / "apps.json"
        self.write_list()
        self.start()

    def write_list(self, **changes):
        apps = {ident: {"name": name, "origin": f"{HOST}:{port}", "program": f"unix/{self.state}/{ident}.sock"}
                for ident, (name, port) in APPS.items()}
        for ident, change in changes.items():
            apps[ident.replace("_", "-")].update(change)
        apps["mailcortex"] = {"name": "MailCortex", "origin": CENTRE, "program": ""}
        self.list.write_text(json.dumps({
            "schema": "helmcortex.caddy-signin.v1", "apps": apps,
            "keyring": {"centre": CENTRE, "account": "Harbour", "inside": ["Files", "Chat"]}}))
        self.list.chmod(0o600)

    def start(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("CADDY_TERMINAL")}
        self.log = open(self.state / "authd.log", "w+")
        self.addCleanup(self.log.close)
        process = subprocess.Popen([sys.executable, str(AUTHD)], start_new_session=True, stderr=self.log,
                                   env={**env, "CADDY_TERMINAL_STATE": str(self.state),
                                        "CADDY_TERMINAL_PAM_CONFDIR": str(self.account.folder),
                                        "CADDY_TERMINAL_ACCOUNTS": str(self.accounts_file),
                                        **{"CADDY_TERMINAL_AUTHD_" + k: v for k, v in self.LIMITS.items()}, **extra})

        def stop():
            process.terminate()
            process.wait(timeout=10)
            self.sock.unlink(missing_ok=True)

        self.stop = stop
        self.addCleanup(stop)
        self.sock = self.state / "authd.sock"
        deadline = time.time() + 15
        while not self.sock.exists():
            self.assertLess(time.time(), deadline, "the verifier did not start")
            time.sleep(0.05)
        time.sleep(0.1)

    def login(self, origin, app=None, password=PASSWORD, client=None):
        return http(self.sock, "POST", "/login", b"password=" + quote(password).encode(),
                    Origin=origin, X_Caddy_App=app, X_Forwarded_For=client)

    def signed_in(self, password=PASSWORD, app="terminal", **more):
        """The cookie of a successful sign-in, or None."""
        headers = self.login(CENTRE if app == "mailcortex" else f"{HOST}:{APPS[app][1]}", app, password, **more)[1]
        return headers["set-cookie"].split(";")[0] if "set-cookie" in headers else None

    def valid(self, cookie, app="terminal"):
        """`cookie`: one, or several at once as a browser sends them."""
        return http(self.sock, "GET", "/check", Cookie=cookie, X_Caddy_App=app)[0] == 204

    def settings(self):
        status, _, body = http(self.sock, "GET", "/settings/keyring", Sec_Fetch_Site="same-origin")
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def change(self, headers=None, raw=None, **fields):
        """One change as the Caddy Keyring sends it: status and answer."""
        fields = {"app": "terminal", "use": "own", "new": OWN, "confirm": PASSWORD, **fields}
        sent = {"Origin": CENTRE, "Content_Type": "application/json", "Sec_Fetch_Site": "same-origin", **(headers or {})}
        if "X_Caddy_Csrf" not in sent:
            sent["X_Caddy_Csrf"] = self.settings()["token"]
        body = raw if raw is not None else json.dumps({k: v for k, v in fields.items() if v is not None}).encode()
        status, _, answer = http(self.sock, "POST", "/settings/keyring", body, **sent)
        return status, json.loads(answer)


class SignIn(Service):
    def test_every_app_signs_in_from_its_own_address(self):
        for ident, (_, port) in APPS.items():
            with self.subTest(app=ident):
                status, headers, _ = self.login(f"{HOST}:{port}", ident)
                self.assertEqual((status, headers.get("location")), (303, "/"))
                for part in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
                    self.assertIn(part, headers["set-cookie"].split("; "))
                self.assertTrue(headers["set-cookie"].startswith("__Host-"))
                self.assertLessEqual(int(re.search(r"Max-Age=(\d+)", headers["set-cookie"])[1]), 4 * 3600)

    def test_wrong_missing_and_lookalike_addresses_are_refused(self):
        bad = [None, "null", "", "*", HOST, HOST + ":1996", HOST + ":7684", HOST + ":76820", HOST + ":7682/",
               HOST + ":7682.evil.example", "http://caddy-host.example.test:7682",
               "https://caddy-host.example.test.evil.example:7682", "https://evil-caddy-host.example.test:7682",
               CENTRE, "https://CADDY-HOST.example.test:7682", f"{HOST}:7682 {HOST}:7683", "https://other.example.test:7682"]
        for app in ("terminal", "emacs"):
            for origin in bad:
                with self.subTest(app=app, origin=origin):
                    status, headers, body = self.login(origin, app)
                    self.assertEqual((status, body), (403, "bad origin\n"))
                    self.assertNotIn("set-cookie", headers)
        # None of those refusals may count towards the lockout.
        self.assertEqual(self.login(f"{HOST}:7682", "terminal")[0], 303)

    def test_one_apps_page_cannot_sign_in_at_another_apps_door(self):
        self.assertEqual(self.login(f"{HOST}:8789", "terminal")[0], 403)
        for unknown in ("no-such-app", None, ""):
            self.assertEqual(self.login(f"{HOST}:7682", unknown)[0], 403)
            self.assertFalse(self.valid(self.signed_in(), unknown), "a door that does not say its app opens nothing")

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

    def test_wrong_passwords_lock_the_client_out(self):
        for _ in range(3):
            self.assertEqual(self.login(HOST + ":7683", "ghosttty-nvim", "wrong")[1]["location"], "/login?error")
        status, headers, body = self.login(HOST + ":7683", "ghosttty-nvim")
        self.assertEqual(status, 429)
        self.assertGreater(int(headers["retry-after"]), 800)
        self.assertIn("Try again in 15 minutes", body)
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


class UserPassword(Service):
    """With nothing set, every door asks for the password of the account that runs the service (R-0397)."""

    def test_the_accounts_own_password_opens_every_door(self):
        for app in (*APPS, "mailcortex"):
            with self.subTest(app=app):
                self.assertTrue(self.signed_in(app=app))
                self.assertFalse(self.signed_in("wrong", app))
                self.assertTrue(self.signed_in(app=app))
        me = pwd.getpwuid(os.getuid()).pw_name
        self.assertEqual(set(self.account.asked()), {"auth " + me, "account " + me}, "no other account is ever asked about")
        self.assertFalse(self.store.exists(), "nothing of the user password is stored")

    def test_a_name_in_the_form_is_ignored(self):
        body = b"username=root&user=root&password=" + quote(PASSWORD).encode()
        self.assertEqual(http(self.sock, "POST", "/login", body, Origin=HOST + ":7682", X_Caddy_App="terminal")[0], 303)
        self.assertNotIn("root", " ".join(self.account.asked()))

    def test_a_password_changed_with_passwd_counts_at_once_and_ends_sessions(self):
        cookie = self.signed_in()
        self.assertTrue(self.valid(cookie))
        self.account.set("changed-with-passwd")
        os.utime(self.accounts_file, (1, 1))
        self.assertFalse(self.valid(cookie))
        self.assertFalse(self.signed_in())
        self.assertTrue(self.signed_in("changed-with-passwd"))

    def test_a_closed_or_expired_account_is_refused(self):
        (self.account.folder / "closed").touch()
        self.assertFalse(self.signed_in())
        self.assertIn("account " + pwd.getpwuid(os.getuid()).pw_name, self.account.asked())

    def test_long_and_odd_passwords_are_never_cut(self):
        long = "\u00e4" * 100 + "&=%+ x"
        self.account.set(long)
        self.assertTrue(self.signed_in(long))
        for bad in (long[:-1], long + "x", long + "\0", "\0", "", " "):
            with self.subTest(length=len(bad)):
                self.stop()
                self.start()
                self.assertFalse(self.signed_in(bad))
        for body in (b"password=a&password=" + quote(long).encode(), b"password=%ff", b"x" * 5000, b""):
            with self.subTest(body=body[:12]):
                self.assertNotIn("set-cookie", http(self.sock, "POST", "/login", body, Origin=HOST + ":7682", X_Caddy_App="terminal")[1])

    def test_a_hanging_check_is_given_up_and_blocks_nobody_else(self):
        self.stop()
        self.start(CADDY_TERMINAL_PAM_SECONDS="3")
        self.assertEqual(self.change(app="mailcortex")[0], 200)
        (self.account.folder / "hang").touch()
        asked, answers = len(self.account.asked()), []
        waiting = [threading.Thread(target=lambda n=n: answers.append(self.login(HOST + ":7682", "terminal", client=f"192.0.2.{n}")))
                   for n in range(3)]
        for thread in waiting:
            thread.start()
        deadline = time.time() + 3
        while len(self.account.asked()) < asked + 3 and time.time() < deadline:
            time.sleep(0.02)
        begun = time.time()
        self.assertTrue(self.signed_in(OWN, "mailcortex"), "an app with its own password does not wait for PAM")
        self.assertLess(time.time() - begun, 1.5)
        self.assertEqual(answers, [], "the hanging checks were still running")
        for thread in waiting:
            thread.join(15)
        self.assertEqual([(status, headers["location"]) for status, headers, _ in answers], [(303, "/login?unavailable")] * 3)
        self.assertFalse([line for line in processes() if str(self.account.folder) in line], "a hanging check was left running")

    def test_a_missing_library_or_rule_is_a_refusal(self):
        for extra in ({"CADDY_TERMINAL_PAM_LIBRARY": "libpam-absent.so.0"}, {"CADDY_TERMINAL_PAM_CONFDIR": str(self.state / "none")},
                      {"CADDY_TERMINAL_PAM_LIBRARY": "libc.so.6"}):
            with self.subTest(extra):
                self.stop()
                self.start(**extra)
                self.assertEqual(self.login(HOST + ":7682", "terminal")[1]["location"], "/login?unavailable")
        self.assertEqual(self.account.asked(), [])

    def test_a_scratch_service_never_asks_about_the_real_account(self):
        """A test stack that forgets its test account must not send wrong passwords to the real one."""
        self.stop()
        self.start(CADDY_TERMINAL_PAM_CONFDIR="")
        self.assertEqual(self.login(HOST + ":7682", "terminal")[1]["location"], "/login?unavailable")
        self.log.seek(0)
        self.assertIn("a test service has to bring its own test account", self.log.read())
        self.assertFalse((self.state / "pam.d").exists())

    def test_the_built_in_rule_brings_no_other_module(self):
        """Hermes: never common-auth, "other" or winbind. libpam loads its modules when a session starts, before any
        question. This starts one with the service's own rule, looks what was loaded, and ends it. Nothing is asked."""
        rule = re.search(r'PAM_RULE = """(.*?)"""', AUTHD.read_text(), re.S)[1]
        self.assertEqual([line.split() for line in rule.splitlines() if line and line[0] != "#"],
                         [["auth", "required", "pam_unix.so"], ["account", "required", "pam_unix.so"]])
        (self.state / "rule").mkdir()
        (self.state / "rule/caddy").write_text(rule)
        (self.state / "empty").mkdir()
        look = """import ctypes, re, sys
pam, handle = ctypes.CDLL("libpam.so.0"), ctypes.c_void_p()
conversation = (ctypes.c_void_p * 2)()
code = pam.pam_start_confdir(b"caddy", b"nobody", ctypes.byref(conversation), sys.argv[1].encode(), ctypes.byref(handle))
print(code == 0, *sorted(set(re.findall(r"pam_\\w+[.]so", open("/proc/self/maps").read()))))
"""
        for folder, seen in (("rule", "True pam_unix.so"), ("empty", "False")):
            done = subprocess.run([sys.executable, "-c", look, str(self.state / folder)], capture_output=True, text=True, timeout=20)
            self.assertEqual(done.stdout.strip(), seen, done.stderr)
        self.assertNotIn("pam_start(", AUTHD.read_text(), "the plain call would read /etc/pam.d")

    def test_each_check_has_a_process_of_its_own(self):
        for _ in range(2):
            self.assertTrue(self.signed_in())
        parents = (self.account.folder / "parents").read_text().split()
        self.assertEqual((len(parents), len(set(parents))), (4, 2), "two checks, each with one question for the password and one for the account")

    def test_the_old_password_file_decides_nothing(self):
        old = self.state / "terminal-auth"
        text = "basic_auth {\n\tsomeone %s\n}\n" % bcrypt.hashpw(b"old-unknown", bcrypt.gensalt(rounds=4)).decode()
        old.write_text(text)
        old.chmod(0)  # and nothing even tries to read it
        sessions = self.state / "authd-sessions.json"
        sessions.write_text(json.dumps({"from-the-old-password": time.time() + 9999}))
        kept = sessions.read_text()
        self.stop()
        self.start()
        self.assertFalse(self.valid("__Host-caddy=from-the-old-password; term_session=from-the-old-password"))
        self.assertFalse(self.signed_in("old-unknown"))
        self.assertTrue(self.signed_in())
        old.chmod(0o600)
        self.assertEqual(old.read_text(), text, "kept for the undo")
        self.assertEqual(sessions.read_text(), kept, "the older service would not start with sessions of the new form in its file")
        self.log.seek(0)
        self.assertNotIn("terminal-auth ", self.log.read())

    def test_the_old_command_only_points_to_settings(self):
        done = subprocess.run([PASSWD], env={**os.environ, "CADDY_TERMINAL_AUTH": str(self.state / "x"), "HOME": str(self.state)},
                              input="typed\ntyped\n", capture_output=True, text=True)
        self.assertEqual((done.returncode, "Caddy Keyring" in done.stderr), (1, True))
        self.assertFalse((self.state / "x").exists() or (self.state / ".local").exists())


class Guessing(Service):
    LIMITS = {"MAX_FAILURES": "3", "SERVICE_FAILURES": "7", "WRONG_SECONDS": "0"}

    def test_the_whole_service_has_a_limit_too(self):
        for n in range(7):
            self.assertEqual(self.login(HOST + ":7682", "terminal", "wrong", f"192.0.2.{n}")[0], 303)
        asked = len(self.account.asked())
        for app in ("terminal", "mailcortex"):
            self.assertFalse(self.signed_in(app=app, client="198.51.100.9"))
        status, answer = self.change()
        self.assertEqual((status, "Too many" in answer["message"]), (429, True))
        self.assertEqual(len(self.account.asked()), asked, "while locked, the account is not asked at all")

    def test_a_client_cannot_rename_itself(self):
        # Caddy puts the address it sees last. What stands before it is the client's own claim.
        for n in range(3):
            self.login(HOST + ":7682", "terminal", "wrong", f"203.0.113.{n}, 192.0.2.1")
        self.assertEqual(self.login(HOST + ":7682", "terminal", client="198.51.100.1, 192.0.2.1")[0], 429)
        self.assertEqual(self.login(HOST + ":7682", "terminal", client="::ffff:192.0.2.1")[0], 429)
        self.assertEqual(self.login(HOST + ":7682", "terminal", client="192.0.2.2")[0], 303)

    def test_guesses_sent_at_the_same_moment_all_count(self):
        answers = []
        crowd = [threading.Thread(target=lambda: answers.append(self.login(HOST + ":7682", "terminal", "wrong", "192.0.2.1")[0]))
                 for _ in range(12)]
        for thread in crowd:
            thread.start()
        for thread in crowd:
            thread.join(30)
        self.assertEqual((answers.count(303), answers.count(429)), (3, 9))

    def test_a_right_password_clears_the_clients_count_only(self):
        for _ in range(3):
            for _ in range(2):
                self.login(HOST + ":7682", "terminal", "wrong", "192.0.2.1")
            self.assertTrue(self.signed_in(client="192.0.2.1"))
        self.login(HOST + ":7682", "terminal", "wrong", "192.0.2.1")
        self.assertFalse(self.signed_in(client="192.0.2.8"), "seven wrong ones from anywhere close the service for a while")

    def test_wrong_confirmations_on_the_keyring_count_as_well(self):
        for _ in range(3):
            self.assertEqual(self.change(confirm="wrong")[0], 403)
        self.assertEqual(self.change()[0], 429)
        self.assertFalse(self.store.exists())


class SlowAnswer(Service):
    LIMITS = {"WRONG_SECONDS": "1.2"}

    def test_a_wrong_password_is_answered_late_a_right_one_at_once(self):
        def lasts(*args, **kwargs):
            begun = time.monotonic()
            self.signed_in(*args, **kwargs)
            return time.monotonic() - begun
        self.change(app="emacs")
        self.assertGreater(lasts("wrong"), 1.2)
        self.assertGreater(lasts("wrong", "emacs"), 1.2)
        self.assertLess(lasts(), 1.2)
        begun = time.monotonic()
        self.assertEqual(self.change(confirm="wrong")[0], 403)
        self.assertGreater(time.monotonic() - begun, 1.2)
        default = re.search(r"WRONG_SECONDS', '([0-9.]+)'", AUTHD.read_text())[1]
        self.assertGreaterEqual(float(default), 2)

    def test_nothing_of_a_body_reaches_the_log(self):
        secret = b"password=never-in-a-log"
        head = b"POST /login HTTP/1.1\r\nHost: x\r\nX-Caddy-App: terminal\r\nOrigin: " + HOST.encode() + b":7682\r\n"
        for request in (head + b"\r\n" + secret + b"\r\n\r\n",  # no length: the body then looks like the next request
                        head + b"Content-Length: 3\r\n\r\n" + secret + b" /x HTTP/1.1\r\n\r\n",
                        head + b"Content-Length: 99999\r\n\r\n" + secret, head + b"Content-Length: x\r\n\r\n" + secret + b"\r\n\r\n",
                        head + b"Transfer-Encoding: chunked\r\n\r\n17\r\n" + secret + b"\r\n0\r\n\r\n",
                        b"GET /login?" + secret + b" HTTP/1.1\r\nHost: x\r\n\r\n", b"POST /" + secret + b" HTTP/1.1\r\nHost: x\r\n\r\n"):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(self.sock))
                client.sendall(request)
                client.shutdown(socket.SHUT_WR)
                try:
                    while client.recv(65536):
                        pass
                except TimeoutError:
                    pass
        self.change(new="never-in-a-log", confirm="never-in-a-log-2")
        self.log.seek(0)
        text = self.log.read()
        self.assertIn("POST /login", text)
        self.assertNotIn("never-in-a-log", text)


class OwnPasswords(Service):
    def test_an_own_password_opens_its_own_app_only(self):
        self.assertEqual([(row["app"], row["name"], row["uses"], row["changed"]) for row in self.settings()["apps"]],
                         [(app, name, "user", None) for app, name in ((*((i, n) for i, (n, _) in APPS.items()), ("mailcortex", "MailCortex")))])
        status, answer = self.change(app="emacs")
        self.assertEqual(status, 200, answer)
        row = next(row for row in answer["apps"] if row["app"] == "emacs")
        self.assertEqual((row["uses"], row["changed"][:4]), ("own", time.strftime("%Y", time.gmtime())))
        self.assertEqual([row["app"] for row in answer["apps"] if row["uses"] == "own"], ["emacs"])
        for number, app in enumerate((*APPS, "mailcortex")):
            with self.subTest(app=app):
                self.assertEqual(bool(self.signed_in(OWN, app, client=f"192.0.2.{number}")), app == "emacs")
                self.assertEqual(bool(self.signed_in(PASSWORD, app, client=f"192.0.2.{number}")), app != "emacs")
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)
        text = self.store.read_text()
        self.assertTrue(re.search(r"\$2b\$1[2-9]\$", text))
        self.log.seek(0)
        for secret in (OWN, PASSWORD, json.dumps(OWN)[1:-1]):
            self.assertNotIn(secret, text + json.dumps(answer) + self.log.read())
        self.stop()
        self.start()
        self.assertTrue(self.signed_in(OWN, "emacs"), "it outlives a restart")
        self.assertEqual(self.change(app="emacs", use="user", new=None)[0], 200)
        self.assertTrue(self.signed_in(app="emacs"))
        self.assertFalse(self.signed_in(OWN, "emacs"))
        self.assertNotIn("$2b$", self.store.read_text())

    def test_sessions_follow_the_password_of_each_app(self):
        user = self.signed_in()
        everywhere = (*APPS, "mailcortex")
        self.assertEqual([app for app in everywhere if self.valid(user, app)], list(everywhere),
                         "one sign-in with the user password serves every app that uses it")
        self.change(app="emacs")
        self.change(app="vscodium-web", new="own-of-codium")
        others = [app for app in everywhere if app not in ("emacs", "vscodium-web")]
        self.assertEqual([app for app in everywhere if self.valid(user, app)], others)
        emacs, codium = self.signed_in(OWN, "emacs"), self.signed_in("own-of-codium", "vscodium-web")
        self.assertEqual([app for app in everywhere if self.valid(emacs, app)], ["emacs"])
        self.assertEqual([app for app in everywhere if self.valid(codium, app)], ["vscodium-web"])
        browser = "; ".join((user, emacs, codium))
        self.assertEqual([app for app in everywhere if self.valid(browser, app)], list(everywhere), "the cookies stand side by side")
        renamed = "__Host-caddy-vscodium-web=" + emacs.split("=", 1)[1]
        self.assertFalse(self.valid(renamed, "vscodium-web") or self.valid("__Host-caddy=" + emacs.split("=", 1)[1]))
        os.utime(self.accounts_file, (1, 1))
        self.assertEqual([app for app in everywhere if self.valid(browser, app)], ["vscodium-web", "emacs"],
                         "passwd ends the sessions made with the user password, and only those")
        user = self.signed_in()
        browser = "; ".join((user, emacs, codium))
        self.change(app="emacs", new="another-own")
        self.assertEqual([app for app in everywhere if not self.valid(browser, app)], ["emacs"])
        self.change(app="emacs", use="user", new=None)
        self.assertFalse(self.valid(browser, "emacs"), "taking the own password away ends the app's older sessions, too")
        self.assertTrue(self.valid(self.signed_in(app="emacs"), "emacs"))

    def test_signing_out_of_one_app(self):
        user = self.signed_in()
        self.change(app="emacs")
        emacs = self.signed_in(OWN, "emacs")
        both = user + "; " + emacs
        self.assertIn("__Host-caddy-emacs=;", http(self.sock, "GET", "/logout", Cookie=both, X_Caddy_App="emacs")[1]["set-cookie"])
        self.assertFalse(self.valid(both, "emacs"))
        self.assertTrue(self.valid(both))
        http(self.sock, "GET", "/logout", Cookie=both, X_Caddy_App="terminal")
        self.assertFalse(self.valid(both) or self.valid(both, "ghosttty"))

    def test_a_new_app_in_the_list_has_an_entry_at_once(self):
        document = json.loads(self.list.read_text())
        document["apps"]["brand-new"] = {"name": "Brand New", "origin": HOST + ":7999", "program": ""}
        self.list.write_text(json.dumps(document))
        self.assertIn({"app": "brand-new", "name": "Brand New", "uses": "user", "changed": None}, self.settings()["apps"])
        self.assertEqual(self.change(app="brand-new")[0], 200)
        self.assertEqual(self.login(HOST + ":7999", "brand-new", OWN)[0], 303)

    def test_a_sign_in_that_overlaps_a_change_gets_no_session(self):
        slow = bcrypt.hashpw(OWN.encode(), bcrypt.gensalt(rounds=14)).decode()  # about a second to check
        self.change()
        kept = json.loads(self.store.read_text())
        kept["apps"]["terminal"]["hash"] = slow
        self.store.write_text(json.dumps(kept))
        result = []
        thread = threading.Thread(target=lambda: result.append(self.signed_in(OWN)))
        thread.start()
        time.sleep(0.15)
        self.assertEqual(self.change(use="user", new=None)[0], 200)
        thread.join(20)
        self.assertFalse(result[0] and self.valid(result[0]))

    def test_unusable_new_passwords_are_refused_whole(self):
        for new, word in (("", "Type"), ("x" * 73, "72"), ("\u00e4" * 37, "72"), ("a\0b", "character"), (PASSWORD, "user password"),
                          (None, "Type"), (["x"], "Type")):
            with self.subTest(new=str(new)[:5]):
                status, answer = self.change(new=new)
                self.assertEqual((status, word in answer["message"]), (400, True), answer)
        self.assertFalse(self.store.exists())
        self.assertEqual(self.change(new="x" * 72)[0], 200)
        self.assertTrue(self.signed_in("x" * 72))
        self.assertFalse(self.signed_in("x" * 73), "bcrypt alone would let this in")

    def test_every_change_needs_the_user_password(self):
        self.change()
        for confirm in ("wrong", OWN, "", None, 5):
            with self.subTest(confirm=confirm):
                self.assertIn(self.change(use="user", new=None, confirm=confirm)[0], (400, 403, 429))
        self.assertEqual(self.settings()["apps"][0]["uses"], "own")

    def test_only_the_centres_own_page_may_ask_for_a_change(self):
        token = self.settings()["token"]
        for headers in ({"Origin": None}, {"Origin": "null"}, {"Origin": HOST + ":7682"}, {"Origin": CENTRE + "0"}, {"Origin": CENTRE + "/"},
                        {"Sec_Fetch_Site": "same-site"}, {"Sec_Fetch_Site": "cross-site"}, {"X_Caddy_Csrf": None}, {"X_Caddy_Csrf": "x"},
                        {"X_Caddy_Csrf": "\u00e4"}, {"Content_Type": "text/plain"}, {"Content_Type": "application/x-www-form-urlencoded"},
                        {"Transfer_Encoding": "chunked"}):
            with self.subTest(headers):
                self.assertIn(self.change({"X_Caddy_Csrf": token, **headers})[0], (403, 413, 415))
        for raw in (b"[]", b"{", b"\xff", b'"x"', b"x" * 5000, b"", b'{"app":"nowhere","use":"own","new":"a","confirm":"b"}',
                    b'{"app":["terminal"],"use":"own","new":"a","confirm":"b"}', b'{"app":"terminal","use":"other","confirm":"b"}'):
            with self.subTest(raw=raw[:20]):
                self.assertIn(self.change({"X_Caddy_Csrf": token}, raw=raw)[0], (400, 413))
        self.assertEqual(self.account.asked(), [], "none of these reaches the password check")
        self.assertFalse(self.store.exists())
        for headers in ({}, {"Sec_Fetch_Site": "cross-site"}, {"Sec_Fetch_Site": "same-origin", "Origin": HOST + ":7682"}):
            self.assertEqual(http(self.sock, "GET", "/settings/keyring", **headers)[0], 403)

    def test_the_page_learns_no_secret(self):
        self.change()
        state = self.settings()
        self.assertEqual((state["account"], state["inside"]), ("Harbour", ["Files", "Chat"]))
        self.assertEqual(set(state), {"account", "apps", "inside", "token"})
        self.assertEqual(set(state["apps"][0]), {"app", "name", "uses", "changed"})

    def test_a_damaged_or_open_store_refuses_instead_of_falling_back(self):
        self.change()
        good = self.store.read_text()
        for text, mode in (("{", 0o600), (good, 0o644), (good.replace("$2b$", "$9$"), 0o600), ('{"apps":[]}', 0o600)):
            with self.subTest(mode=mode, text=text[:3]):
                self.store.write_text(text)
                self.store.chmod(mode)
                self.assertFalse(self.signed_in() or self.signed_in(OWN))
                self.assertEqual(http(self.sock, "GET", "/settings/keyring", Sec_Fetch_Site="same-origin")[0], 503)
                self.assertEqual(self.store.read_text(), text)
                self.stop()
                self.start()

    def test_a_change_that_cannot_be_written_is_not_reported_as_done(self):
        token, cookie = self.settings()["token"], self.signed_in()
        self.state.chmod(0o500)
        try:
            status, answer = self.change({"X_Caddy_Csrf": token})
        finally:
            self.state.chmod(0o700)
        self.assertEqual((status, "Nothing was changed" in answer["message"]), (503, True))
        self.assertTrue(self.valid(cookie))
        self.assertEqual([path.name for path in self.state.iterdir() if path.name.startswith(".")], [])

    def test_the_sign_in_page_says_which_password_it_wants(self):
        def page():
            return http(self.sock, "GET", "/login", X_Caddy_App="terminal")[2]
        self.assertIn("Your Harbour user password", page())
        self.assertIn('autocomplete="current-password"', page())
        self.change()
        self.assertIn("Terminal’s own password, set in Caddy Keyring", page())


class ScratchCentre:
    """The public files the password page reads from the Centre, on a scratch address with TLS of its own."""

    PNG = b"\x89PNG\r\n\x1a\n" + b"scratch icon"

    def __init__(self, folder):
        self.files, self.delay, self.asked = {}, 0, []
        folder.mkdir()
        self.certificate = folder / "centre.crt"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-days", "2", "-subj", "/CN=caddy-host.example.test", "-addext", "subjectAltName=DNS:caddy-host.example.test",
                        "-keyout", str(folder / "centre.key"), "-out", str(self.certificate)], check=True, capture_output=True, timeout=30)
        centre = self

        class Answer(http_server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                centre.asked.append((self.path, sorted(name.lower() for name in self.headers)))
                time.sleep(centre.delay)
                body = centre.files.get(self.path)
                self.send_response(404 if body is None else 200)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                self.wfile.write(body or b"")

            def log_message(self, *_):
                pass

        self.server = http_server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *_: None  # the service hangs up on a slow or oversized answer
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.certificate, folder / "centre.key")
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.origin = f"{HOST}:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.put("/dock/icons/terminal.png", self.PNG)

    def put(self, path, value):
        self.files[path] = value if isinstance(value, bytes) else json.dumps(value).encode()

    def choose(self, theme, bright="light", machine="caddy", **colours):
        """What Settings writes when he picks a theme, and the theme as the Centre publishes it."""
        self.put("/settings/settings.json", {"schema": "helmcortex.caddy-settings.v1", "theme": bright, "desktop_themes": {
            "elsewhere": {"theme": "other", "color_scheme_preference": "auto"},
            machine: {"theme": theme, "color_scheme_preference": "auto"}}})
        look = {"panel": "#c0c0c0", "control": "#c1c1c1", "document": "#fefefe", "text": "#010101", "muted": "#606060",
                "shine": "#f0f0f0", "shadow": "#808080", "outline": "#404040", "scheme": "light",
                "font": "sans-serif", "size": 12, **colours}
        self.put(f"/themes/{theme}/resolved-theme.json", {"contractVersion": 1, "themeId": theme, "scheme": look["scheme"], "tokens": {
            "surface": {"panel": look["panel"], "input": look["document"]}, "text": {"primary": look["text"], "secondary": look["muted"]},
            "action": {"background": look["control"]},
            "border": {"highlight": look["shine"], "shadow": look["shadow"], "strong": look["outline"]},
            "metrics": {"fontFamily": look["font"], "fontSizePx": look["size"]}}})

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class PasswordPage(Service):
    """The page itself (R-0431): Caddy's own look, one form for every app, and the way to the Keyring."""

    PLAIN = "--be-panel:#d8d8d8"

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="caddy-centre-")
        self.addCleanup(folder.cleanup)
        self.centre = ScratchCentre(pathlib.Path(folder.name) / "centre")
        self.addCleanup(self.centre.close)
        super().setUp()

    def start(self, **extra):
        super().start(SSL_CERT_FILE=str(self.centre.certificate), **extra)

    def write_list(self, **changes):
        super().write_list(**changes)
        document = json.loads(self.list.read_text())
        document["keyring"]["centre"] = self.centre.origin
        self.list.write_text(json.dumps(document))

    def page(self, target="/login", app="terminal"):
        status, headers, body = http(self.sock, "GET", target, X_Caddy_App=app)
        self.assertEqual((status, headers["cache-control"], headers["referrer-policy"]), (200, "no-store", "same-origin"))
        return body

    def test_the_page_wears_the_chosen_theme_and_the_next_page_a_new_one(self):
        self.centre.choose("windows-98")
        page = self.page()
        for value in ("--be-panel:#c0c0c0", "--be-control:#c1c1c1", "--be-document:#fefefe", "--be-text:#010101", "--be-muted:#606060",
                      "--be-shine:#f0f0f0", "--be-shadow:#808080", "--be-outline:#404040",
                      "color-scheme:light", "--size:12px"):
            self.assertIn(value, page)
        self.centre.choose("night", panel="#454545", text="#ffffff", scheme="dark", font="Noto Sans", size=14)
        page = self.page()
        for value in ("--be-panel:#454545", "--be-text:#ffffff", "color-scheme:dark", '"Noto Sans"', "--size:14px"):
            self.assertIn(value, page)
        self.assertNotIn("#c0c0c0", page)

    def test_the_button_can_be_read_in_every_theme(self):
        # Some published themes give a button colour that is the text colour, or close to it.
        for control, used in (("#fff", "#454545"), ("#c8c8c8", "#454545"), ("#2a2a2a", "#2a2a2a")):
            with self.subTest(control=control):
                self.centre.choose("night", panel="#454545", text="#ffffff", control=control, scheme="dark")
                self.assertIn(f"--be-control:{used};", self.page())

    def test_the_beos_look_follows_light_and_dark(self):
        names = ("panel", "control", "document", "text", "muted", "shine", "shadow", "outline")
        for bright, first in (("light", "#d0d0"), ("dark", "#2020")):
            sheet = "/* --be-panel: #bad000; */\n:root {\n" + "".join(f"  --be-{n}: {first}{i:02d};\n" for i, n in enumerate(names))
            self.centre.put("/theme/beos.css" if bright == "light" else "/theme/beos-dark.css", (sheet + "}\n").encode())
        for bright, value in (("light", "#d0d000"), ("dark", "#202000")):
            for machine in ("caddy", "elsewhere"):  # chosen, or no choice at all for this desktop
                with self.subTest(bright=bright, machine=machine):
                    self.centre.choose("beos-r5", bright, machine=machine)
                    page = self.page()
                    self.assertIn(f"--be-panel:{value}", page)
                    self.assertIn(f"color-scheme:{bright}", page)

    def test_without_a_readable_theme_the_page_is_plain_and_never_an_error(self):
        settings = "/settings/settings.json"
        self.centre.choose("windows-98")
        good = dict(self.centre.files)
        broken = {"no settings": (settings, None), "no json": (settings, b"<html>"), "a list": (settings, []), "odd themes": (settings, {"desktop_themes": 7}),
                  "a path as theme": (settings, {"desktop_themes": {"caddy": {"theme": "../../settings"}}}),
                  "no theme file": ("/themes/windows-98/resolved-theme.json", None), "half a theme": ("/themes/windows-98/resolved-theme.json", {"tokens": {"surface": {}}}),
                  "far too long": (settings, b" " * 2_000_000), "not text": (settings, b"\xff\xfe"), "deep": (settings, b"[" * 100_000)}
        for what, (path, value) in broken.items():
            with self.subTest(what):
                self.centre.files = dict(good)
                if value is None:
                    del self.centre.files[path]
                else:
                    self.centre.put(path, value)
                page = self.page()
                self.assertIn(self.PLAIN, page)
                self.assertIn("<h1>Terminal</h1>", page)
        self.centre.files, self.centre.delay = good, 30
        begun = time.monotonic()
        self.assertIn(self.PLAIN, self.page())
        self.assertLess(time.monotonic() - begun, 4, "a Centre that hangs holds nobody up")
        self.centre.close()
        self.assertIn(self.PLAIN, self.page())

    def test_only_a_checked_value_gets_into_the_page(self):
        for field, value in (("panel", "red;}</style><script>x()</script>"), ("panel", "url(https://evil.test/x)"), ("text", "#12345g"),
                             ("muted", "#fff\n"), ("shine", 5), ("control", None), ("outline", "var(--x)"),
                             ("font", 'x";}body{background:url(//evil.test)'), ("font", ["a"]), ("size", "12px;}"), ("size", 900), ("size", True),
                             ("size", float("nan")), ("scheme", "dark;}")):
            with self.subTest(field=field, value=value):
                self.centre.choose("windows-98", **{field: value})
                page = self.page()
                self.assertIn(self.PLAIN, page)
                for trace in ("evil", "<script", "var(--x)", "#12345g", "900", "dark;}"):
                    self.assertNotIn(trace, page)

    def test_the_page_brings_everything_along(self):
        self.centre.choose("windows-98")
        status, headers, page = http(self.sock, "GET", "/login", X_Caddy_App="terminal")
        policy = headers["content-security-policy"]
        self.assertEqual(status, 200)
        for rule in ("default-src 'none'", "img-src data:", "form-action 'self'", "base-uri 'none'"):
            self.assertIn(rule, policy)
        self.assertNotIn("script-src", policy)
        self.assertNotRegex(page, r"(?i)<script|<link|@import|url\(|\son[a-z]+=")
        self.assertEqual(re.findall(r'src="([^"]{0,22})', page), ["data:image/png;base64,"])
        # The Centre is asked for its public files and learns nothing about the visitor.
        self.assertEqual({path for path, _ in self.centre.asked},
                         {"/settings/settings.json", "/themes/windows-98/resolved-theme.json", "/dock/icons/terminal.png"})
        http(self.sock, "GET", "/login", X_Caddy_App="terminal", Cookie="x=secret", X_Forwarded_For="192.0.2.7")
        for _, names in self.centre.asked:
            self.assertFalse({"cookie", "x-forwarded-for", "referer"} & set(names))

    def test_every_app_has_its_icon_name_one_field_and_one_button(self):
        self.centre.choose("windows-98")
        for ident in (*APPS, "mailcortex"):
            self.centre.put(f"/dock/icons/{ident}.png", self.centre.PNG + ident.encode())
        for ident, name in [(ident, row[0]) for ident, row in APPS.items()] + [("mailcortex", "MailCortex")]:
            with self.subTest(app=ident):
                page = self.page(app=ident)
                self.assertIn(base64.b64encode(self.centre.PNG + ident.encode()).decode(), page)
                self.assertIn(f"<h1>{name}</h1>", page)
                self.assertEqual((page.count("<input"), page.count("<button"), page.count("<form")), (1, 1, 1))
                # Relative, so that the same page also works where MailCortex shows it, below a path of the Centre.
                self.assertIn('method="post" action="login"', page)
        for icon in (b"<svg onload=x()>", self.centre.PNG + b"x" * 100_000):
            self.centre.put("/dock/icons/terminal.png", icon)
            page = self.page()
            self.assertNotIn("<img", page)
            self.assertIn("--be-panel:#c0c0c0", page)

    def test_each_trouble_has_its_own_clear_line(self):
        self.centre.choose("windows-98")
        program = FakeProgram(self.state / "terminal.sock")
        self.assertNotIn('role="alert"', self.page())
        self.assertRegex(self.page("/login?error"), r'role="alert">Wrong password\.')
        self.assertRegex(self.page("/login?locked", "mailcortex"), r'role="alert">Too many wrong passwords\.')
        self.assertRegex(self.page("/login?unavailable"), r'role="alert">The password could not be checked just now\.')
        self.assertRegex(self.page("/login?auth"), r'role="status">Sign in to continue\.')
        program.close()
        for target in ("/login", "/login?auth"):
            self.assertRegex(self.page(target), r'role="alert">Terminal is not reachable just now\.')
        self.assertRegex(self.page("/login?error"), r'role="alert">Wrong password\.')
        self.assertNotIn("not reachable", self.page(app="mailcortex"), "it has no program that could be asked")
        for _ in range(3):
            self.login(HOST + ":7682", "terminal", "wrong")
        status, _, page = self.login(HOST + ":7682", "terminal")
        self.assertEqual(status, 429)
        self.assertRegex(page, r'role="alert">Too many wrong passwords\. Try again in 15 minutes\.')
        self.assertIn("--be-panel:#c0c0c0", page)

    def test_the_way_to_the_keyring(self):
        self.centre.choose("windows-98")
        self.assertIn(f'<a href="{self.centre.origin}/apps/settings/keyring.html">', self.page())
        self.list.write_text(json.dumps({key: value for key, value in json.loads(self.list.read_text()).items() if key != "keyring"}))
        page = self.page()
        self.assertNotIn("<a ", page)
        self.assertIn(self.PLAIN, page)

    def test_the_supervisors_question_never_waits_for_the_centre(self):
        self.centre.choose("windows-98")
        http(self.sock, "GET", "/login")
        http(self.sock, "GET", "/login", X_Caddy_App="no-such-app")
        self.assertEqual(self.centre.asked, [])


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

    def test_emacs_finds_icons_and_image_loaders_in_a_bare_environment(self):
        out = self.root / "env"
        _, env = self.emacs_env(f"echo $XDG_DATA_DIRS $GUIX_GDK_PIXBUF_MODULE_FILES > {out}\n")
        loaders = self.root / "theme/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache"
        loaders.parent.mkdir(parents=True)
        loaders.touch()
        bare = {"HOME": str(self.root), "PATH": os.environ["PATH"], "CADDY_EMACS_THEME_PROFILE": str(self.root / "theme"),
                **{k: v for k, v in env.items() if k.startswith("CADDY_EMACS_")}}
        run = subprocess.run([EMACS_SERVE], env=bare, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(out.read_text().split(), [f"{self.root}/theme/share:/usr/local/share:/usr/share", str(loaders)])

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
