#!/usr/bin/env python3
"""Tests for the DotCortex GhostTTY + Neovim ttyd lane (R-0294 / R-0311)."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX_SCRIPT = REPO_ROOT / "all/.local/bin/ghosttty-ttyd-index"
GHOSTTTY_SERVE = REPO_ROOT / "all/.local/bin/caddy-ghosttty-serve"
NVIM_SERVE = REPO_ROOT / "all/.local/bin/caddy-ghosttty-nvim-serve"
APPS_SSV = REPO_ROOT / "all/.app/manifest/apps.ssv"
APP_ORG = REPO_ROOT / "app.org"

SAMPLE_BUNDLE = (
    "async function init(){}\n"
    "class Terminal{}\n"
    "class FitAddon{}\n"
    "export { init, Terminal, FitAddon };\n"
)


class GhostttyNeovimLaneTests(unittest.TestCase):
    def test_bash_syntax_all_three_scripts(self) -> None:
        for script in (INDEX_SCRIPT, GHOSTTTY_SERVE, NVIM_SERVE):
            self.assertTrue(script.is_file(), f"missing {script}")
            self.assertTrue(os.access(script, os.X_OK), f"not executable: {script}")
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, f"bash -n failed for {script}: {res.stderr}")

    def test_apps_manifest_pins_ghostty_web_sha256(self) -> None:
        expected = (
            "https://registry.npmjs.org/ghostty-web/-/ghostty-web-0.4.0.tgz",
            "sha256=90bf473b6c7f43ab5e52ee98d8295e04fb1c6b07b928e9795489df1e8cb8802e",
            "strip=1",
        )
        for path in (APPS_SSV, APP_ORG):
            text = path.read_text(encoding="utf-8")
            for needle in expected:
                self.assertIn(needle, text, f"{needle} missing from {path}")

    def test_index_builder_generates_and_caches_valid_html(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ghosttty-idx-") as tmp:
            root = pathlib.Path(tmp)
            bundle = root / "ghostty-web.js"
            bundle.write_text(SAMPLE_BUNDLE, encoding="utf-8")
            cache = root / "cache"
            env = {
                **os.environ,
                "GHOSTTY_TTYD_BUNDLE": str(bundle),
                "GHOSTTY_TTYD_CACHE": str(cache),
                "GHOSTTY_TTYD_FONT_SIZE": "16",
                "GHOSTTY_TTYD_FONT_FAMILY": "SFMono Nerd Font, monospace",
            }
            res1 = subprocess.run([str(INDEX_SCRIPT)], env=env, capture_output=True, text=True)
            self.assertEqual(res1.returncode, 0, res1.stderr)
            out_path = pathlib.Path(res1.stdout.strip())
            self.assertTrue(out_path.is_file())
            self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o700)

            html = out_path.read_text(encoding="utf-8")
            self.assertIn("const ghosttyWeb = { init: init, Terminal: Terminal, FitAddon: FitAddon };", html)
            self.assertIn('["tty"]', html)
            self.assertIn('ws.binaryType = "arraybuffer"', html)
            self.assertIn("JSON.stringify({ columns: term.cols, rows: term.rows })", html)
            self.assertIn('sendFrame("0\\n")', html)
            self.assertIn("buf[0] = 0x30;", html)

            mtime1 = out_path.stat().st_mtime_ns
            res2 = subprocess.run([str(INDEX_SCRIPT)], env=env, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(out_path.stat().st_mtime_ns, mtime1)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_page_starts_and_takes_text_from_a_phone_keyboard(self) -> None:
        """Runs the page's own script against a terminal with the functions ghostty-web 0.4.0 really has.

        That version has no onBinary: calling it ended the page with a TypeError before it had
        connected (R-0396). It also cancels beforeinput, which is how a phone keyboard types.
        """
        bundle_js = (
            "async function i0(){}\n"
            "class T0{constructor(){this.cols=80;this.rows=24}loadAddon(){}open(){}onData(f){globalThis.typed=f}"
            "onResize(){}write(t){globalThis.shown=t}}\n"
            "class F0{fit(){}}\nexport { i0 as init, T0 as Terminal, F0 as FitAddon };\n"
        )
        stubs = """
const box={textContent:'',on:{},addEventListener(n,f){this.on[n]=f}};
globalThis.document={getElementById:()=>box,addEventListener(){}};
globalThis.window=globalThis;globalThis.addEventListener=()=>{};
globalThis.location={protocol:'https:',host:'h:7683',pathname:'/'};
const sent=[];globalThis.WebSocket=class{static OPEN=1;constructor(u,p){this.url=u;this.p=p;this.readyState=1;globalThis.ws=this}send(d){sent.push(new TextDecoder().decode(d))}};
setTimeout(()=>{ws.onopen();const go=(inputType,data,isComposing=false)=>box.on.beforeinput({inputType,data,isComposing,preventDefault(){}});
typed('k');go('insertText','ls -la');go('insertCompositionText','half',true);go('insertLineBreak',null);go('insertParagraph',null);go('deleteContentBackward',null);go('insertFromPaste','p');
console.log(JSON.stringify({url:ws.url,error:box.textContent,sent}))},50);
"""
        with tempfile.TemporaryDirectory(prefix="ghosttty-page-") as tmp:
            root = pathlib.Path(tmp)
            (root / "b.js").write_text(bundle_js, encoding="utf-8")
            env = {**os.environ, "GHOSTTY_TTYD_BUNDLE": str(root / "b.js"), "GHOSTTY_TTYD_CACHE": str(root / "cache")}
            html = pathlib.Path(subprocess.run([str(INDEX_SCRIPT)], env=env, capture_output=True, text=True, check=True).stdout.strip()).read_text()
            script = html.split('<script type="module">\n', 1)[1].split("\n</script>", 1)[0]
            (root / "page.mjs").write_text(stubs + script, encoding="utf-8")
            res = subprocess.run(["node", str(root / "page.mjs")], capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        seen = json.loads(res.stdout)
        self.assertEqual(seen["error"], "")
        self.assertEqual(seen["url"], "wss://h:7683/ws")
        self.assertEqual(seen["sent"][2:], ["0k", "0ls -la", "0\r", "0\r", "0\x7f"])

    def test_index_builder_rejects_bad_inputs_and_script_breakout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ghosttty-bad-") as tmp:
            root = pathlib.Path(tmp)
            bundle = root / "ghostty-web.js"
            bundle.write_text(SAMPLE_BUNDLE, encoding="utf-8")
            base_env = {
                **os.environ,
                "GHOSTTY_TTYD_BUNDLE": str(bundle),
                "GHOSTTY_TTYD_CACHE": str(root / "cache"),
            }
            # Extra arg
            self.assertEqual(
                subprocess.run([str(INDEX_SCRIPT), "extra"], env=base_env, capture_output=True).returncode, 2
            )
            # Non-numeric font size
            self.assertEqual(
                subprocess.run([str(INDEX_SCRIPT)], env={**base_env, "GHOSTTY_TTYD_FONT_SIZE": "16px"}, capture_output=True).returncode, 2
            )
            # Quote or angle brackets (script breakout) in font family
            for bad_font in ('bad"font', "</script><script>alert(1)</script>"):
                self.assertEqual(
                    subprocess.run([str(INDEX_SCRIPT)], env={**base_env, "GHOSTTY_TTYD_FONT_FAMILY": bad_font}, capture_output=True).returncode,
                    2,
                    f"should reject font family {bad_font!r}",
                )
            # </script breakout in bundle (both lowercase and uppercase)
            for tag in ("// </script>\n", "// </SCRIPT>\n"):
                bad_bundle = root / ("bad_" + ("upper" if "SCRIPT" in tag else "lower") + ".js")
                bad_bundle.write_text(SAMPLE_BUNDLE + tag, encoding="utf-8")
                res = subprocess.run(
                    [str(INDEX_SCRIPT)],
                    env={**base_env, "GHOSTTY_TTYD_BUNDLE": str(bad_bundle)},
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(res.returncode, 0, f"should reject {tag!r}")
                self.assertIn("refusing to inline", res.stderr)

    def test_serve_scripts_reject_tcp_sockets_and_unsafe_cwd(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ghosttty-guard-") as tmp:
            root = pathlib.Path(tmp)
            fake_bin = root / "fake"
            fake_bin.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(0o755)
            real_dir = root / "work"
            real_dir.mkdir()
            link_dir = root / "link"
            link_dir.symlink_to(real_dir)

            for script, prefix, extra_env in (
                (GHOSTTTY_SERVE, "CADDY_GHOSTTTY", {}),
                (NVIM_SERVE, "CADDY_NVIM", {"CADDY_NVIM_BIN": str(fake_bin)}),
            ):
                base_env = {
                    **os.environ,
                    f"{prefix}_TTYD": str(fake_bin),
                    f"{prefix}_INDEX": str(fake_bin),
                    f"{prefix}_STATE": str(root / "state"),
                    f"{prefix}_RUN_DIR": str(root / "state/run"),
                    f"{prefix}_SOCKET": str(root / "state/run/test.sock"),
                    f"{prefix}_CWD": str(real_dir),
                    **extra_env,
                }
                # TCP / non-sock refused
                for bad_sock in ("127.0.0.1:7683", "relative.sock", str(root / "a:b.sock")):
                    r = subprocess.run([str(script), "--check"], env={**base_env, f"{prefix}_SOCKET": bad_sock}, capture_output=True)
                    self.assertEqual(r.returncode, 2, f"{script} should reject socket {bad_sock}")
                # Relative, missing, and symlinked cwd refused
                for bad_cwd in ("relative/dir", str(root / "missing"), str(link_dir)):
                    r = subprocess.run([str(script), "--check"], env={**base_env, f"{prefix}_CWD": bad_cwd}, capture_output=True)
                    self.assertEqual(r.returncode, 2, f"{script} should reject cwd {bad_cwd}")
                # Valid config with absent socket -> --check exits 3 (down)
                r = subprocess.run([str(script), "--check"], env=base_env, capture_output=True)
                self.assertEqual(r.returncode, 3, f"{script} --check should exit 3 when down")

            # Relative NVIM_BIN refused
            r = subprocess.run(
                [str(NVIM_SERVE), "--check"],
                env={
                    **os.environ,
                    "CADDY_NVIM_TTYD": str(fake_bin),
                    "CADDY_NVIM_INDEX": str(fake_bin),
                    "CADDY_NVIM_BIN": "nvim",
                    "CADDY_NVIM_SOCKET": str(root / "test.sock"),
                    "CADDY_NVIM_CWD": str(real_dir),
                },
                capture_output=True,
            )
            self.assertEqual(r.returncode, 2)

    def test_serve_scripts_create_0600_socket_and_pass_clean_argv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ghosttty-run-") as tmp:
            root = pathlib.Path(tmp)
            real_dir = root / "work"
            real_dir.mkdir()
            fake_idx = root / "idx.sh"
            fake_idx.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{root}/index.html'\n", encoding="utf-8")
            fake_idx.chmod(0o755)
            fake_nvim = root / "nvim"
            fake_nvim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_nvim.chmod(0o755)

            argv_log = root / "argv.txt"
            fake_ttyd = root / "ttyd"
            fake_ttyd.write_text(
                "#!/usr/bin/env python3\n"
                "import os, socket, sys, time\n"
                f"open({str(argv_log)!r}, 'w').write('\\n'.join(sys.argv[1:]) + '\\n')\n"
                "sock_path = sys.argv[sys.argv.index('-i') + 1]\n"
                "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
                "s.bind(sock_path)\n"
                "os.chmod(sock_path, 0o666)\n"
                "s.listen(1)\n"
                "time.sleep(0.4)\n"
                "s.close()\n",
                encoding="utf-8",
            )
            fake_ttyd.chmod(0o755)

            sock_path = root / "state/run/nvim.sock"
            env = {
                **os.environ,
                "CADDY_NVIM_TTYD": str(fake_ttyd),
                "CADDY_NVIM_INDEX": str(fake_idx),
                "CADDY_NVIM_BIN": str(fake_nvim),
                "CADDY_NVIM_STATE": str(root / "state"),
                "CADDY_NVIM_RUN_DIR": str(root / "state/run"),
                "CADDY_NVIM_SOCKET": str(sock_path),
                "CADDY_NVIM_CWD": str(real_dir),
            }
            res = subprocess.run([str(NVIM_SERVE)], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(stat.S_IMODE((root / "state").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((root / "state/run").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o600)
            argv = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(argv, ["-W", "-i", str(sock_path), "-I", f"{root}/index.html", "-w", str(real_dir), str(fake_nvim)])


if __name__ == "__main__":
    unittest.main()
