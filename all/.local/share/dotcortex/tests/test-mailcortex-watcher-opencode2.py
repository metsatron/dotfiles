#!/usr/bin/env python3
"""The OpenCode adapter wakes OpenCode 2 through /api/session/{id}/prompt."""
from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
WATCHER = ROOT / "all/.local/bin/mailcortex-seat-watcher"


def load_watcher():
    loader = importlib.machinery.SourceFileLoader("mailcortex_watcher_oc2", str(WATCHER))
    spec = importlib.util.spec_from_loader("mailcortex_watcher_oc2", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mailcortex_watcher_oc2"] = module
    loader.exec_module(module)
    return module


watcher = load_watcher()


class Response:
    def __init__(self, payload, status=200, raw=None):
        self.status = status
        self.body = raw if raw is not None else json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


HTML = b"<!doctype html><html><body>OpenCode</body></html>"


class FakeServer:
    """One OpenCode server, v1 or v2, recording every request."""

    def __init__(self, v2: bool):
        self.v2 = v2
        self.calls = []
        self.messages = [{"info": {"id": "msg_old"}}]

    def __call__(self, request, timeout=None, **kwargs):
        url, method = request.full_url, request.method
        self.calls.append((method, url, dict(request.header_items()), request.data))
        if url.endswith("/openapi.json"):
            if self.v2:
                return Response({"openapi": "3.1.0", "info": {"title": "opencode HttpApi"}})
            return Response(None, status=404, raw=b"not found")
        if method == "POST":
            self.messages.append({"info": {"id": "msg_new"}})
            return Response({"data": {"id": "msg_new"}})
        if "/message" in url:
            if self.v2 and "/api/" not in url:
                return Response(None, raw=HTML)  # OpenCode 2 serves its web app here
            return Response({"data": self.messages, "cursor": None} if "/api/" in url else self.messages)
        if url.endswith("/api/session/active"):
            return Response({"data": {}})
        return Response({"data": {"id": "ses_x", "location": {"directory": "/proj"}}})


class OpenCode2Wake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.auth = Path(self.tmp.name) / "auth"
        self.auth.write_text("opencode:secret\n")
        os.chmod(self.auth, 0o600)
        self.record = {"opencode_url": "http://localhost", "opencode_session": "ses_x",
                       "opencode_directory": "/proj", "opencode_auth_file": str(self.auth)}

    def tearDown(self):
        self.tmp.cleanup()

    def adapter(self, server):
        adapter = watcher.OpenCodeAdapter(opener=server)
        adapter.VERIFY_SECONDS = 2.0
        adapter.VERIFY_INTERVAL = 0.0
        return adapter

    def posts(self, server):
        return [c for c in server.calls if c[0] == "POST"]

    def test_opencode2_is_recognised_from_its_own_api_description(self):
        self.assertTrue(self.adapter(FakeServer(v2=True))._is_opencode2(self.record))
        self.assertFalse(self.adapter(FakeServer(v2=False))._is_opencode2(self.record))

    def test_opencode2_wake_uses_the_api_prompt_route_with_credentials(self):
        server = FakeServer(v2=True)
        self.adapter(server).deliver(self.record, "ses_x", "wake text <a@b.helm>")
        [(method, url, headers, data)] = self.posts(server)
        self.assertEqual(url, "http://localhost/api/session/ses_x/prompt")
        body = json.loads(data)
        self.assertEqual(body["text"], "wake text <a@b.helm>")
        self.assertIs(body["resume"], True)
        self.assertTrue(body["id"].startswith("msg_"))
        expected = "Basic " + base64.b64encode(b"opencode:secret").decode()
        self.assertEqual(headers.get("Authorization"), expected)
        self.assertFalse(any("prompt_async" in c[1] for c in server.calls))

    def test_the_same_wake_text_reuses_one_message_id(self):
        first, second = FakeServer(v2=True), FakeServer(v2=True)
        self.adapter(first).deliver(self.record, "ses_x", "same wake")
        self.adapter(second).deliver(self.record, "ses_x", "same wake")
        self.assertEqual(json.loads(self.posts(first)[0][3])["id"],
                         json.loads(self.posts(second)[0][3])["id"])

    def test_old_servers_keep_prompt_async_and_now_get_credentials_too(self):
        server = FakeServer(v2=False)
        self.adapter(server).deliver(self.record, "ses_x", "wake")
        [(method, url, headers, data)] = self.posts(server)
        self.assertIn("/session/ses_x/prompt_async", url)
        self.assertIn("Authorization", headers)


if __name__ == "__main__":
    unittest.main()
