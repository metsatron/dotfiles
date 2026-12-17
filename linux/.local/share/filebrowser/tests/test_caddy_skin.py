"""Unit tests for FileBrowser caddy-skin v1 listener, second patch, and canonical CSS."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[5]
PATCHES_DIR = Path(__file__).resolve().parents[1] / "patches"
BUILD_SCRIPT = Path(__file__).resolve().parents[3] / "bin" / "filebrowser-milkdown-build"
SERVE_SCRIPT = REPO_ROOT / "all" / ".local" / "bin" / "filebrowser-serve"
OFFICE_HELPER = Path(__file__).resolve().parents[3] / "bin" / "filebrowser-office"
SKIN_PATCH = PATCHES_DIR / "caddy-skin.patch"
SKIN_CSS = PATCHES_DIR / "filebrowser.css"


def _extract_caddy_skin_js_from_patch() -> str:
    """Reconstruct frontend/public/caddy-skin.js from caddy-skin.patch."""
    text = SKIN_PATCH.read_text(encoding="utf-8")
    in_file = False
    in_hunk = False
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("diff --git "):
            in_file = "b/frontend/public/caddy-skin.js" in line
            in_hunk = False
            continue
        if not in_file:
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            lines.append(line[1:])
    assert lines, "Could not extract frontend/public/caddy-skin.js from caddy-skin.patch"
    return "\n".join(lines) + "\n"


class TestFileBrowserCaddySkin(unittest.TestCase):
    def test_patch_sha_pinned_in_builder_and_milkdown_payload_untouched(self):
        assert SKIN_PATCH.is_file(), f"Missing {SKIN_PATCH}"
        assert SKIN_CSS.is_file(), f"Missing {SKIN_CSS}"
        assert BUILD_SCRIPT.is_file(), f"Missing {BUILD_SCRIPT}"

        actual_sha = hashlib.sha256(SKIN_PATCH.read_bytes()).hexdigest()
        builder = BUILD_SCRIPT.read_text(encoding="utf-8")
        assert f"skin_patch_sha={actual_sha}" in builder, (
            f"Builder skin_patch_sha does not match {actual_sha}"
        )
        # Milkdown payload pin must remain untouched.
        assert "patch_sha=0f1a967082f903b7d539f4a8ae64b943c6649b7608663bb6c8242891832350f2" in builder
        # Public DotCortex repo hygiene: no hardcoded fleet tailnet hostnames in patch.
        patch_text = SKIN_PATCH.read_text(encoding="utf-8")
        assert not re.search(r"(?<!example)\.ts\.net", patch_text), (
            "caddy-skin.patch must not hardcode tailnet hostnames; origins come from config only"
        )

    def test_canonical_stylesheet_has_universal_tokens_and_scrollbars(self):
        css = SKIN_CSS.read_text(encoding="utf-8")
        for token in (
            "--gtk-bg-normal",
            "--gtk-base-normal",
            "--gtk-fg-normal",
            "--gtk-text-normal",
            "--be-panel",
            "--be-document",
            "--be-text",
            "--be-selection",
            "--be-sb-size",
            "--gtk-pm-button-normal-src",
            "--gtk-pm-scrollbar-slider-src",
            "--gtk-pm-scrollbar-trough-src",
        ):
            assert token in css, f"Missing expected token {token} in canonical filebrowser.css"
        assert "scrollbar-color:" in css
        assert "::-webkit-scrollbar-thumb" in css
        assert ".custom-scrollbar" in css and "display: none !important" in css

    def test_listener_protocol_sanitization_and_standalone_behavior(self):
        js_src = _extract_caddy_skin_js_from_patch()
        probe = r"""
const skin = require(process.argv[1]);

const CENTRE = 'https://centre.example:1996';

// Helper mock DOM + window + localStorage
function makeEnv({ embedded = true, originsRaw = CENTRE, initialStorage = {} }) {
  const attrs = {};
  const styleProps = {};
  const link = { id: 'caddy-skin-css', media: 'not all', disabled: false };
  const store = { ...initialStorage };
  const sent = [];
  const listeners = {};
  const parentWin = {
    postMessage: (msg, targetOrigin) => sent.push({ msg, targetOrigin }),
  };
  const win = {
    parent: embedded ? parentWin : null,
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
  };
  win.self = win;
  win.top = embedded ? parentWin : win;

  const doc = {
    documentElement: {
      style: {
        setProperty: (k, v) => { styleProps[k] = v; },
        removeProperty: (k) => { delete styleProps[k]; },
      },
      setAttribute: (k, v) => { attrs[k] = String(v); },
    },
    getElementById: (id) => (id === 'caddy-skin-css' ? link : null),
    addEventListener: () => {},
  };
  const localStorage = {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
  };
  const client = skin.createCaddySkinClient({ window: win, document: doc, localStorage, originsRaw });
  return { client, attrs, styleProps, link, store, sent, parentWin };
}

// 1. Standalone (window.self === window.top): does not apply cached skin, does not post hello.
const cachedPayload = JSON.stringify({
  v: 1,
  origin: CENTRE,
  theme: { id: 'serenity', family: 'serenityos', scheme: 'light', gtkPixmap: true },
  tokens: { '--be-panel': '#d4d0c8' },
});
const standalone = makeEnv({ embedded: false, initialStorage: { 'caddy-skin:v1': cachedPayload } });
standalone.client.start();

// 2. Embedded: restores from localStorage before first paint AND posts hello with explicit origin.
const embedded = makeEnv({ embedded: true, initialStorage: { 'caddy-skin:v1': cachedPayload } });
embedded.client.start();
const restoredAttrs = { ...embedded.attrs };
const restoredProps = { ...embedded.styleProps };
const restoredLinkMedia = embedded.link.media;

// 3. Negative security tests on onMessage:
// 3a. Wrong origin ignored.
const wrongOriginRes = embedded.client.onMessage({
  source: embedded.parentWin,
  origin: 'https://evil.example',
  data: {
    type: 'caddy-skin',
    v: 1,
    theme: { id: 'evil', family: 'evil', scheme: 'dark', gtkPixmap: false },
    tokens: { '--be-panel': '#ff0000' },
  },
});

// 3b. Wrong source (not window.parent) ignored.
const wrongSourceRes = embedded.client.onMessage({
  source: {},
  origin: CENTRE,
  data: {
    type: 'caddy-skin',
    v: 1,
    theme: { id: 'evil', family: 'evil', scheme: 'dark', gtkPixmap: false },
    tokens: { '--be-panel': '#ff0000' },
  },
});

// 3c. Mixed valid + malicious tokens: bad name, foreign url(, over-length, semicolon injection all dropped; valid tokens kept!
const overLen = 'a'.repeat(513);
const mixedRes = embedded.client.onMessage({
  source: embedded.parentWin,
  origin: CENTRE,
  data: {
    type: 'caddy-skin',
    v: 1,
    theme: { id: 'serenity-catppuccin-mocha', family: 'serenityos', scheme: 'dark', gtkPixmap: true },
    tokens: {
      '--be-panel': '#1e1e2e',
      '--gtk-bg-normal': 'rgba(30, 30, 46, 0.95)',
      '--gtk-pm-button-normal-src': `url("${CENTRE}/themes/serenity-catppuccin-mocha/gtk/button-normal.png")`,
      '--gtk-pm-button-normal-slice': '4 4 4 4 fill',
      '--be-font-ui': 'DejaVu Sans, sans-serif',
      '--evil-foo': '#ff00ff',
      'background': '#ff00ff',
      '--gtk-pm-evil-src': 'url("https://evil.example/x.png")',
      '--gtk-pm-escape-src': '\\75rl("https://evil.example/x.png")',
      '--gtk-pm-imageset-src': 'image-set("https://evil.example/x.png" 1x)',
      '--gtk-pm-webkit-imageset-src': '-webkit-image-set("https://evil.example/x.png" 1x)',
      '--gtk-pm-var-src': 'var(--other)',
      '--gtk-pm-traversal-src': `url("${CENTRE}/themes/../etc/passwd")`,
      '--gtk-pm-pct-traversal-src': `url("${CENTRE}/themes/%2e%2e/x")`,
      '--be-overlong': overLen,
      '--be-inject': '#000; background: red',
    },
  },
});

// 3d. Unconfigured origins (empty meta content) -> fail closed, accept nothing and send nothing.
const unconfigured = makeEnv({ embedded: true, originsRaw: '', initialStorage: { 'caddy-skin:v1': cachedPayload } });
unconfigured.client.start();
const unconfiguredMsgRes = unconfigured.client.onMessage({
  source: unconfigured.parentWin,
  origin: CENTRE,
  data: {
    type: 'caddy-skin',
    v: 1,
    theme: { id: 'serenity', family: 'serenityos', scheme: 'light', gtkPixmap: true },
    tokens: { '--be-panel': '#d4d0c8' },
  },
});

// 4. Switching to non-pixmap theme removes stale --gtk-pm-* tokens.
const afterMixedKeys = Object.keys(embedded.styleProps).sort();
const switchBeosRes = embedded.client.onMessage({
  source: embedded.parentWin,
  origin: CENTRE,
  data: {
    type: 'caddy-skin',
    v: 1,
    theme: { id: 'beos-r5', family: 'beos', scheme: 'light', gtkPixmap: false },
    tokens: { '--be-panel': '#d8d8d8', '--gtk-bg-normal': '#d8d8d8' },
  },
});

console.log(JSON.stringify({
  standaloneSent: standalone.sent,
  standaloneAttrs: standalone.attrs,
  standaloneLinkMedia: standalone.link.media,
  embeddedSent: embedded.sent,
  restoredAttrs,
  restoredProps,
  restoredLinkMedia,
  wrongOriginRes,
  wrongSourceRes,
  mixedRes,
  afterMixedKeys,
  switchBeosRes,
  finalAttrs: embedded.attrs,
  finalProps: embedded.styleProps,
  unconfiguredOrigins: unconfigured.client.allowedOrigins,
  unconfiguredSent: unconfigured.sent,
  unconfiguredMsgRes,
  unconfiguredAttrs: unconfigured.attrs,
}));
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(js_src)
            js_path = Path(fh.name)
        try:
            res = subprocess.run(["node", "-e", probe, str(js_path)], capture_output=True, text=True, check=True)
            out = json.loads(res.stdout)
        finally:
            js_path.unlink(missing_ok=True)

        # Standalone leaves stock default untouched.
        self.assertEqual(out["standaloneSent"], [])
        self.assertEqual(out["standaloneAttrs"], {})
        self.assertEqual(out["standaloneLinkMedia"], "not all")

        # Embedded restores before first paint and posts hello to explicit origin (never '*').
        self.assertEqual(out["restoredLinkMedia"], "all")
        self.assertEqual(out["restoredAttrs"]["data-desktop-theme"], "serenity")
        self.assertEqual(out["restoredProps"]["--be-panel"], "#d4d0c8")
        self.assertEqual(len(out["embeddedSent"]), 1)
        self.assertEqual(out["embeddedSent"][0]["msg"], {"type": "caddy-skin-hello", "v": 1})
        self.assertEqual(out["embeddedSent"][0]["targetOrigin"], "https://centre.example:1996")

        # Negative security tests (including CSS escape & image-set bypasses).
        self.assertFalse(out["wrongOriginRes"])
        self.assertFalse(out["wrongSourceRes"])
        self.assertTrue(out["mixedRes"])
        self.assertEqual(
            out["afterMixedKeys"],
            [
                "--be-font-ui",
                "--be-panel",
                "--gtk-bg-normal",
                "--gtk-pm-button-normal-slice",
                "--gtk-pm-button-normal-src",
            ],
        )

        # Unconfigured origins fail closed.
        self.assertEqual(out["unconfiguredOrigins"], [])
        self.assertEqual(out["unconfiguredSent"], [])
        self.assertFalse(out["unconfiguredMsgRes"])
        self.assertEqual(out["unconfiguredAttrs"], {})

        # Switching to beos-r5 cleans up stale --gtk-pm-* tokens.
        self.assertTrue(out["switchBeosRes"])
        self.assertEqual(out["finalAttrs"]["data-desktop-theme"], "beos-r5")
        self.assertEqual(out["finalAttrs"]["data-gtk-pixmap"], "false")
        self.assertEqual(out["finalAttrs"]["data-resolved-color-scheme"], "light")
        self.assertEqual(out["finalProps"], {"--be-panel": "#d8d8d8", "--gtk-bg-normal": "#d8d8d8"})


class TestFileBrowserServeCaddySkinEnv(unittest.TestCase):
    """Tests for the non-executing caddy-skin.env loader in filebrowser-serve."""

    def _run_serve(
        self,
        *,
        env_file_content: str | None = None,
        caller_origins: str | None = None,
        use_office_helper: bool = False,
    ) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            cfg_dir = fake_home / ".config" / "filebrowser"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.yaml").write_text("server:\n  port: 9091\n", encoding="utf-8")
            if env_file_content is not None:
                (cfg_dir / "caddy-skin.env").write_text(env_file_content, encoding="utf-8")

            fake_bin = root / "fake-filebrowser"
            fake_bin.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                "print('ENV_JSON:' + json.dumps({\n"
                "    'has_origins': 'FILEBROWSER_CADDY_SKIN_ORIGINS' in os.environ,\n"
                "    'origins': os.environ.get('FILEBROWSER_CADDY_SKIN_ORIGINS'),\n"
                "    'has_other': 'OTHER_VAR' in os.environ,\n"
                "    'argv': sys.argv[1:],\n"
                "}))\n",
                encoding="utf-8",
            )
            fake_bin.chmod(0o755)

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home),
                "FILEBROWSER_CONFIG": str(cfg_dir),
                "FILEBROWSER_BIN": str(fake_bin),
                "FILEBROWSER_OFFICE_HELPER": (
                    str(OFFICE_HELPER) if use_office_helper else str(root / "no-office-helper")
                ),
            }
            if caller_origins is not None:
                env["FILEBROWSER_CADDY_SKIN_ORIGINS"] = caller_origins

            res = subprocess.run(
                [str(SERVE_SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            for line in res.stdout.splitlines():
                if line.startswith("ENV_JSON:"):
                    return json.loads(line[len("ENV_JSON:") :])
            self.fail(f"Missing ENV_JSON marker in stdout={res.stdout!r} stderr={res.stderr!r}")

    def test_missing_caddy_skin_env_is_fail_closed(self):
        out = self._run_serve(env_file_content=None)
        self.assertFalse(out["has_origins"])
        self.assertIsNone(out["origins"])

    def test_empty_and_comment_only_caddy_skin_env_is_fail_closed(self):
        for content in (
            "",
            "\n# comment only\n   \n",
            'FILEBROWSER_CADDY_SKIN_ORIGINS=""\n',
            "FILEBROWSER_CADDY_SKIN_ORIGINS='   '\n",
        ):
            out = self._run_serve(env_file_content=content)
            self.assertFalse(out["has_origins"], f"Expected unset for {content!r}")

    def test_valid_caddy_skin_env_with_comments_and_quotes(self):
        out = self._run_serve(
            env_file_content=(
                "# Machine-local Caddy skin origins\r\n"
                "\r\n"
                '  FILEBROWSER_CADDY_SKIN_ORIGINS="https://centre.example:1996,https://alt.example:1996"  \r\n'
            )
        )
        self.assertTrue(out["has_origins"])
        self.assertEqual(out["origins"], "https://centre.example:1996,https://alt.example:1996")

        # Single quotes without trailing newline.
        out_sq = self._run_serve(env_file_content="FILEBROWSER_CADDY_SKIN_ORIGINS='https://centre.example:1996'")
        self.assertEqual(out_sq["origins"], "https://centre.example:1996")

        # Unquoted value.
        out_unq = self._run_serve(env_file_content="FILEBROWSER_CADDY_SKIN_ORIGINS=https://centre.example:1996\n")
        self.assertEqual(out_unq["origins"], "https://centre.example:1996")

    def test_hostile_lines_are_not_executed_and_other_vars_not_exported(self):
        with tempfile.TemporaryDirectory() as marker_dir:
            m1 = Path(marker_dir) / "pwn1"
            m2 = Path(marker_dir) / "pwn2"
            m3 = Path(marker_dir) / "pwn3"
            out = self._run_serve(
                env_file_content=(
                    f"$(touch {m1})\n"
                    f"`touch {m2}`\n"
                    "OTHER_VAR=1\n"
                    "export OTHER_VAR=2\n"
                    'FILEBROWSER_CADDY_SKIN_ORIGINS="https://centre.example:1996"\n'
                )
            )
            self.assertFalse(m1.exists(), "Command substitution in caddy-skin.env was executed!")
            self.assertFalse(m2.exists(), "Backtick substitution in caddy-skin.env was executed!")
            self.assertFalse(out["has_other"], "Unrelated variable OTHER_VAR must not be exported")
            self.assertEqual(out["origins"], "https://centre.example:1996")

            # Even inside the value itself, command substitution must never execute.
            out_val = self._run_serve(
                env_file_content=f"FILEBROWSER_CADDY_SKIN_ORIGINS=$(touch {m3})\n"
            )
            self.assertFalse(m3.exists(), "Command substitution inside value was executed!")
            self.assertEqual(out_val["origins"], f"$(touch {m3})")

    def test_explicit_caller_env_takes_precedence(self):
        out = self._run_serve(
            env_file_content='FILEBROWSER_CADDY_SKIN_ORIGINS="https://from-file.example:1996"\n',
            caller_origins="https://from-caller.example:2996",
        )
        self.assertEqual(out["origins"], "https://from-caller.example:2996")

        # Explicit empty string from caller also wins over file.
        out_empty = self._run_serve(
            env_file_content='FILEBROWSER_CADDY_SKIN_ORIGINS="https://from-file.example:1996"\n',
            caller_origins="",
        )
        self.assertTrue(out_empty["has_origins"])
        self.assertEqual(out_empty["origins"], "")

    def test_office_helper_exec_preserves_caddy_skin_origins(self):
        out = self._run_serve(
            env_file_content='FILEBROWSER_CADDY_SKIN_ORIGINS="https://centre.example:1996"\n',
            use_office_helper=True,
        )
        self.assertTrue(out["has_origins"])
        self.assertEqual(out["origins"], "https://centre.example:1996")

    def test_filebrowser_serve_has_no_tailnet_hostnames(self):
        serve_text = SERVE_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn(".ts.net", serve_text)


if __name__ == "__main__":
    unittest.main()
