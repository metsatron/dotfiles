#!/usr/bin/env python3
"""False values must not count as measurements, and real drops must still be seen."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(os.environ.get("ROUTING_WATCH") or Path(__file__).resolve().parents[1] / "all/.local/lib/dotcortex/claude_routing_watch.py")
spec = importlib.util.spec_from_file_location("routing_watch", SOURCE)
watch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watch)


def answer(n, thinking=200, model="claude-opus-5-6", geo="global", **extra):
    usage = {"input_tokens": 2, "output_tokens": 400, "cache_read_input_tokens": 90000, "cache_creation_input_tokens": 500,
             "service_tier": "standard", "inference_geo": geo}
    if thinking is not None:
        usage["output_tokens_details"] = {"thinking_tokens": thinking}
    return {"type": "assistant", "uuid": "u%d" % n, "requestId": "r%d" % n, "effort": "high",
            "timestamp": "2026-12-28T%02d:%02d:00.000Z" % (n // 60, n % 60),
            "message": {"id": "m%d" % n, "model": model, "usage": usage, "content": [{"type": "text", "text": "x"}]}, **extra}


def restored(n):
    row = answer(n, _offline_compaction_usage=None)
    row["message"]["usage"] = None
    return row


class FalseValues(unittest.TestCase):
    def run_rows(self, rows):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "s.jsonl")
            Path(path).write_text("".join(json.dumps(row) + "\n" for row in rows))
            session = watch.SessionWatch(path, "s", {**watch.default_config(), "state_dir": folder}, persist=False)
            found = session.process_incremental(finalize_all=True)
            return session.state, [" ".join(t["evidence"] or []) for t in found if t["kind"] == "degraded"]

    def test_answers_restored_by_a_compaction_are_no_measurement(self):
        state, alarms = self.run_rows([restored(n) for n in range(60)] + [answer(n) for n in range(60, 100)])
        self.assertEqual(alarms, [])
        self.assertEqual((state["unmeasured"], state["machine"]["n_requests"]), (60, 40))

    def test_unknown_thinking_is_not_zero_thinking(self):
        self.assertEqual(self.run_rows([answer(n, thinking=None) for n in range(60)])[1], [])

    def test_a_location_that_is_not_available_is_no_drift(self):
        self.assertEqual(self.run_rows([answer(1, model="claude-haiku-4-5", geo="not_available")])[1], [])
        self.assertIn("inference_geo", self.run_rows([answer(1, geo="elsewhere")])[1][0])

    def test_an_unrecorded_route_is_no_change(self):
        def route(provider, credential, minute):
            return {"type": "api-request-route", "provider": provider, "credential": credential, "timestamp": "2026-12-28T00:%02d:00Z" % minute}
        real, blank = ("anthropic", "login"), ("unrecorded", "unrecorded")
        for order in ((real, blank, real), (blank, real, blank)):
            self.assertEqual(self.run_rows([route(*way, minute=n) for n, way in enumerate(order)])[1], [])
        self.assertIn("route change", self.run_rows([route(*real, 1), route("elsewhere", "key", 2)])[1][0])

    def test_a_real_drop_is_still_seen_right_after_a_compaction(self):
        alarms = self.run_rows([restored(n) for n in range(60)] + [answer(n, thinking=0) for n in range(60, 100)])[1]
        self.assertEqual(len(alarms), 1)
        self.assertIn("Zero-thinking spike: 100% of last 25 turns", alarms[0])


if __name__ == "__main__":
    unittest.main()
