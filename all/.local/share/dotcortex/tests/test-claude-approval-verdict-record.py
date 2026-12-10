#!/usr/bin/env python3
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[5]
ENGINE = REPO / "all/.local/lib/dotcortex/claude_approval_kikin.py"
FIXTURE = Path(__file__).resolve().parent / "fixtures/canonical-vectors.json"
# The shared vectors, byte for byte as the Telegram plugin fork reads them (CORE/TelegramPlugin/gate/fixtures/canonical-vectors.json).
FIXTURE_SHA256 = "e3475643b4125e54e381c820d8c7e94577f3f310a883c09042facc7f40720b53"

SPEC = importlib.util.spec_from_file_location("verdict_engine", ENGINE)
engine = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(engine)


def strict_parse(text):
    """The contract's parse step: strict JSON, no duplicate keys, integers only. Refusals carry the contract's reason."""
    def pairs(items):
        seen = set()
        for name, _ in items:
            if name in seen:
                raise engine.VerdictRefuse("duplicate-key")
            seen.add(name)
        return dict(items)

    def whole(token):
        if token == "-0":
            raise engine.VerdictRefuse("number")
        value = int(token)
        if abs(value) > 2 ** 53 - 1:
            raise engine.VerdictRefuse("number")
        return value

    def refuse_number(_token):
        raise engine.VerdictRefuse("number")

    try:
        return json.loads(text, object_pairs_hook=pairs, parse_int=whole, parse_float=refuse_number, parse_constant=refuse_number)
    except engine.VerdictRefuse:
        raise
    except (ValueError, RecursionError):
        raise engine.VerdictRefuse("not-json")


class SharedVectorTests(unittest.TestCase):
    def test_fixture_is_byte_identical_to_the_plugin_side(self):
        self.assertEqual(hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), FIXTURE_SHA256)

    def test_every_vector_gives_the_same_key_or_the_same_refusal(self):
        document = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], 1)
        self.assertGreaterEqual(len(document["vectors"]), 30)
        for vector in document["vectors"]:
            with self.subTest(vector["name"]):
                try:
                    parsed = strict_parse(vector["input_preview"])
                    canonical, key = engine.verdict_key(vector["tool_name"], parsed)
                except engine.VerdictRefuse as refusal:
                    self.assertFalse(vector["ok"], f"unexpected refusal {refusal}")
                    self.assertEqual(str(refusal), vector["reason"])
                else:
                    self.assertTrue(vector["ok"], "expected a refusal")
                    self.assertEqual(canonical, vector["canonical"])
                    self.assertEqual(key, vector["key"])

    def test_the_size_limit_matches_the_plugin_side(self):
        self.assertEqual(engine.verdict_key("Bash", "a" * (1024 * 1024 - 2))[0][:1], '"')
        with self.assertRaises(engine.VerdictRefuse) as caught:
            engine.verdict_key("Bash", "a" * (1024 * 1024 - 1))
        self.assertEqual(str(caught.exception), "too-large")

    def test_bool_is_not_a_number_and_floats_are_refused(self):
        self.assertEqual(engine.verdict_key("Bash", {"a": True, "b": False})[0], '{"a":true,"b":false}')
        for value in (1.0, 2.5, float("inf"), float("nan")):
            with self.assertRaises(engine.VerdictRefuse):
                engine.verdict_key("Bash", {"a": value})


class RecordCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.home = base / "home"
        self.state = self.home / ".claude/channels/telegram-auryn"
        self.state.mkdir(parents=True)
        for folder in (self.home, self.home / ".claude", self.home / ".claude/channels", self.state):
            os.chmod(folder, 0o700)
        self.gate = self.state / "gate"
        self.root = base / "DotCortex"
        (self.root / "FORGE/bin").mkdir(parents=True)
        (self.root / ".git").mkdir()
        (self.root / "README.md").write_text("synthetic\n")
        self.scratch = base / "scratch"
        self.scratch.mkdir()
        self.template = json.loads((REPO / "all/.config/dotcortex/claude-approval-canary.kikin.v1.json").read_text())
        self.read_input = {"file_path": str(self.root / "README.md"), "description": "Read the readme"}

    def event(self, tool_name="Read", tool_input=None, session="session-one"):
        return {"hook_event_name": "PermissionRequest", "tool_name": tool_name, "session_id": session, "cwd": str(self.root),
                "tool_input": self.read_input if tool_input is None else tool_input}

    def manifest(self, allow=True, present_refusal="deny", records=None, name="manifest.json"):
        data = json.loads(json.dumps(self.template))
        data["gate_inversion"] = {"enabled": False, "present_refusal": present_refusal}
        data["roots"] = [str(self.root)]
        data["scratch_roots"] = [str(self.scratch)]
        for item in data["classes"]:
            item["enabled"] = allow and item["name"] == "local_read"
        if records is not None:
            data["verdict_records"] = records
        path = self.scratch / name
        path.write_text(json.dumps(data))
        return path

    def environment(self, manifest, state="default"):
        env = {**os.environ, "HOME": str(self.home), "SO_APPROVAL_KIKIN_MANIFEST": str(manifest), "SO_APPROVAL_KIKIN_LOG": os.devnull,
               "SO_APPROVAL_MORNING_QUEUE": str(self.scratch / "queue.jsonl")}
        env.pop("TELEGRAM_STATE_DIR", None)
        if state == "default":
            env["TELEGRAM_STATE_DIR"] = str(self.state)
        elif state is not None:
            env["TELEGRAM_STATE_DIR"] = str(state)
        return env

    def run_engine(self, event, manifest, state="default"):
        return subprocess.run([sys.executable, str(ENGINE)], input=json.dumps(event), text=True, capture_output=True,
                              env=self.environment(manifest, state), timeout=60, check=False)

    def records(self):
        if not self.gate.is_dir():
            return []
        return sorted(p for p in self.gate.iterdir() if re.fullmatch(r"[0-9a-f]{32}\.\d+\.json", p.name))

    def read(self, path):
        return json.loads(path.read_text())


ENABLED = {"enabled": True}


class WriterTests(RecordCase):
    def test_an_allow_writes_one_record_with_the_contract_fields(self):
        completed = self.run_engine(self.event(), self.manifest(records=ENABLED))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")
        files = self.records()
        self.assertEqual(len(files), 1)
        record = self.read(files[0])
        key = engine.verdict_key("Read", self.read_input)[1]
        self.assertEqual(files[0].name, key[:32] + ".1.json")
        self.assertEqual(record["schema"], 1)
        self.assertEqual(record["key"], key)
        self.assertEqual(record["tool_name"], "Read")
        self.assertEqual(record["decision"], "allow")
        self.assertEqual(record["seq"], 1)
        self.assertEqual(record["session_id"], "session-one")
        self.assertEqual(record["reason"], "local_read")
        self.assertEqual(record["context"], {"description": "Read the readme", "cwd": str(self.root)})
        self.assertRegex(record["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(set(record), {"schema", "key", "tool_name", "decision", "seq", "ts", "session_id", "reason", "context"})

    def test_modes_are_private(self):
        self.run_engine(self.event(), self.manifest(records=ENABLED))
        self.assertEqual(self.gate.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.records()[0].stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.gate.iterdir() if p.name.endswith(".tmp")], [])

    def test_a_deferred_request_writes_a_deny_record_and_still_defers(self):
        completed = self.run_engine(self.event(), self.manifest(allow=False, present_refusal="deny", records=ENABLED))
        self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "deny")
        record = self.read(self.records()[0])
        self.assertEqual(record["decision"], "deny")
        self.assertEqual(record["reason"], "local_read_disabled")

    def test_a_request_left_to_the_human_writes_a_defer_record_and_prints_nothing(self):
        completed = self.run_engine(self.event(), self.manifest(allow=False, present_refusal="ask", records=ENABLED))
        self.assertEqual(completed.stdout.strip(), "")
        self.assertEqual(self.read(self.records()[0])["decision"], "defer")

    def test_seq_counts_consumed_records_too(self):
        manifest = self.manifest(records=ENABLED)
        self.run_engine(self.event(), manifest)
        first = self.records()[0]
        first.rename(first.with_name(first.name + ".consumed"))
        self.run_engine(self.event(), manifest)
        self.assertEqual([self.read(p)["seq"] for p in self.records()], [2])
        self.run_engine(self.event(), manifest)
        self.assertEqual([self.read(p)["seq"] for p in self.records()], [2, 3])

    def test_the_verdict_is_identical_with_and_without_records(self):
        for allow, refusal in ((True, "deny"), (False, "deny"), (False, "ask")):
            with self.subTest(allow=allow, refusal=refusal):
                off = self.run_engine(self.event(), self.manifest(allow, refusal, records=None, name="off.json"))
                on = self.run_engine(self.event(), self.manifest(allow, refusal, records=ENABLED, name="on.json"))
                self.assertEqual(off.returncode, on.returncode)
                self.assertEqual(self.normalise(off.stdout), self.normalise(on.stdout))

    def normalise(self, text):
        return re.sub(r"queue item [0-9a-f]{24}", "queue item X", text)

    def test_off_by_default_and_for_every_wrong_setting(self):
        for name, records in (("missing", None), ("false", {"enabled": False}), ("string", {"enabled": "true"}), ("one", {"enabled": 1}),
                              ("list", ["enabled"]), ("empty", {}), ("null", None)):
            with self.subTest(name):
                completed = self.run_engine(self.event(), self.manifest(records=records, name=name + ".json"))
                self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")
                self.assertFalse(self.gate.exists())

    def test_nothing_is_written_without_a_trusted_state_folder(self):
        manifest = self.manifest(records=ENABLED)
        outside = Path(self.temp.name) / "elsewhere"
        outside.mkdir()
        os.chmod(outside, 0o700)
        wrong_name = self.home / ".claude/channels/not-telegram"
        wrong_name.mkdir()
        os.chmod(wrong_name, 0o700)
        open_state = self.home / ".claude/channels/telegram-fable"
        open_state.mkdir()
        os.chmod(open_state, 0o770)
        link = self.home / ".claude/channels/telegram-haiku"
        link.symlink_to(self.state)
        for label, state in (("unset", None), ("outside the channels folder", outside), ("name does not match", wrong_name),
                             ("group writable", open_state), ("a symlink", link)):
            with self.subTest(label):
                completed = self.run_engine(self.event(), manifest, state=state)
                self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")
                self.assertEqual(self.records(), [])
                self.assertFalse((open_state / "gate").exists() or (outside / "gate").exists() or (wrong_name / "gate").exists())

    def test_the_plain_telegram_folder_is_accepted(self):
        plain = self.home / ".claude/channels/telegram"
        plain.mkdir()
        os.chmod(plain, 0o700)
        self.run_engine(self.event(), self.manifest(records=ENABLED), state=plain)
        self.assertEqual(len(list((plain / "gate").iterdir())), 1)

    def test_an_untrusted_gate_folder_is_not_written(self):
        self.gate.mkdir()
        os.chmod(self.gate, 0o770)
        completed = self.run_engine(self.event(), self.manifest(records=ENABLED))
        self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")
        self.assertEqual(list(self.gate.iterdir()), [])

    def test_a_gate_folder_that_cannot_be_written_never_changes_the_verdict(self):
        self.gate.mkdir()
        os.chmod(self.gate, 0o500)
        self.addCleanup(os.chmod, self.gate, 0o700)
        completed = self.run_engine(self.event(), self.manifest(records=ENABLED))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")

    def test_an_input_that_cannot_be_keyed_writes_nothing(self):
        manifest = self.manifest(records=ENABLED)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}):
            for tool_input in ({"a": 1.5}, {"a": 2 ** 60}, {"a": "\ud800"}, {"\ud800": 1}):
                engine._write_verdict_record(self.event(tool_input=tool_input), json.loads(manifest.read_text()), "allow", "x")
            engine._write_verdict_record({"tool_name": None, "tool_input": {}}, json.loads(manifest.read_text()), "allow", "x")
            engine._write_verdict_record("not a dict", json.loads(manifest.read_text()), "allow", "x")
        self.assertEqual(self.records(), [])

    def test_concurrent_identical_requests_get_distinct_sequence_numbers(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        errors = []

        def work():
            try:
                engine._write_verdict_record(self.event(), data, "allow", "local_read")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}):
            threads = [threading.Thread(target=work) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(self.read(p)["seq"] for p in self.records()), list(range(1, 9)))

    def test_losing_the_race_to_create_the_gate_folder_still_writes_the_record(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        real_mkdir = os.mkdir

        def other_process_won(path, mode=0o777):
            real_mkdir(path, mode)           # the other hook process created it a moment before us
            raise FileExistsError(path)

        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}), \
                mock.patch("os.mkdir", side_effect=other_process_won):
            engine._write_verdict_record(self.event(), data, "allow", "local_read")
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.gate.stat().st_mode & 0o777, 0o700)

    def test_a_taken_sequence_number_moves_on_to_the_next(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        key = engine.verdict_key("Read", self.read_input)[1]
        self.gate.mkdir()
        os.chmod(self.gate, 0o700)
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}), \
                mock.patch.object(engine, "_vr_next_seq", return_value=1):    # the scan says 1 is free, but another process just took 1 to 3
            for taken in (1, 2, 3):
                (self.gate / f"{key[:32]}.{taken}.json").write_text("{}")
            engine._write_verdict_record(self.event(), data, "allow", "local_read")
        self.assertEqual(self.read(self.gate / f"{key[:32]}.4.json")["seq"], 4)
        for taken in (1, 2, 3):   # nothing that was already there is overwritten
            self.assertEqual((self.gate / f"{key[:32]}.{taken}.json").read_text(), "{}")

    def test_old_files_are_pruned_and_nothing_else_is_touched(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        self.gate.mkdir()
        os.chmod(self.gate, 0o700)
        key = engine.verdict_key("Read", self.read_input)[1]
        other = "ab" * 16
        old = [self.gate / f"{other}.1.json", self.gate / f"{other}.2.json.consumed", self.gate / f".{other}.3.json.0123456789ab.tmp"]
        recent = self.gate / f"{other}.4.json"
        stranger = self.gate / "notes.txt"
        for path in old + [recent, stranger]:
            path.write_text("{}")
        for path in old + [stranger]:
            os.utime(path, (1_000_000, 1_000_000))
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}):
            engine._write_verdict_record(self.event(), data, "allow", "local_read")
        self.assertEqual([p.exists() for p in old], [False, False, False])
        self.assertTrue(recent.exists())
        self.assertTrue(stranger.exists())          # not a record file: left alone however old
        self.assertEqual(len(self.records()), 2)    # the recent one and the new one

    def test_pruning_failures_never_stop_the_record(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        self.gate.mkdir()
        os.chmod(self.gate, 0o700)
        old = self.gate / ("cd" * 16 + ".1.json")
        old.write_text("{}")
        os.utime(old, (1_000_000, 1_000_000))
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}), \
                mock.patch("os.unlink", side_effect=PermissionError("no")):
            engine._write_verdict_record(self.event(), data, "allow", "local_read")
        key = engine.verdict_key("Read", self.read_input)[1]
        self.assertTrue((self.gate / f"{key[:32]}.1.json").exists() or any(p.name.startswith(key[:32]) for p in self.gate.iterdir()))

    def test_the_writer_never_raises(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}):
            for target in ("os.link", "os.open", "os.listdir", "os.mkdir", "json.dumps"):
                with self.subTest(target), mock.patch(target, side_effect=OSError("boom")):
                    self.assertIsNone(engine._write_verdict_record(self.event(), data, "allow", "x"))

    def test_the_record_carries_only_the_gates_own_words(self):
        data = json.loads(self.manifest(records=ENABLED).read_text())
        long_text = "w" * 5000
        event = self.event(tool_input={"file_path": str(self.root / "README.md"), "description": long_text})
        event["transcript_path"] = "/secret/transcript.jsonl"
        event["prompt"] = "SECRET-PROMPT"
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "TELEGRAM_STATE_DIR": str(self.state)}):
            engine._write_verdict_record(event, data, "deny", "line one\nline two " + "r" * 500)
        text = self.records()[0].read_text()
        record = json.loads(text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("transcript", text)
        self.assertEqual(len(record["context"]["description"]), 300)
        self.assertLessEqual(len(record["reason"]), 200)
        self.assertNotIn("\n", record["reason"])

    def test_a_record_is_written_before_the_answer_is_printed(self):
        source = ENGINE.read_text()
        for decision, marker in (("allow", "sys.stdout.write(json.dumps(ALLOW_OUTPUT"), ("deny", "sys.stdout.write(json.dumps(_deny_output(message)")):
            call = f"_write_verdict_record(event, manifest, '{decision}', reason)"
            self.assertEqual(source.count(call), 1, call)
            self.assertLess(source.index(call), source.index(marker, source.index(call)), decision)
        self.assertEqual(source.count("_write_verdict_record(event, manifest, 'defer', reason)"), 1)


class ShapeLogTests(RecordCase):
    def test_off_by_default(self):
        self.run_engine(self.event(), self.manifest(records=ENABLED))
        self.assertFalse((self.state / "hook-input-shapes.jsonl").exists())

    def test_one_line_per_input_with_names_and_lengths_only(self):
        manifest = self.manifest(records={"enabled": False, "log_shapes": True})
        secret = {"file_path": str(self.root / "README.md"), "description": "SECRET-DESCRIPTION", "limit": 5, "flags": ["a", "b"]}
        self.run_engine(self.event(tool_input=secret), manifest)
        self.run_engine(self.event(tool_input=secret), manifest)
        path = self.state / "hook-input-shapes.jsonl"
        text = path.read_text()
        self.assertNotIn("SECRET", text)
        self.assertNotIn(str(self.root), text)
        lines = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(len(lines), 2)
        line = lines[0]
        self.assertEqual(line["keys"], ["cwd", "hook_event_name", "session_id", "tool_input", "tool_name"])
        self.assertEqual(line["lengths"]["tool_name"], 4)
        self.assertEqual(line["tool_input"]["description"], {"type": "string", "len": len("SECRET-DESCRIPTION")})
        self.assertEqual(line["tool_input"]["limit"], {"type": "int"})
        self.assertEqual(line["tool_input"]["flags"], {"type": "array", "len": 2})
        self.assertEqual(line["keyed"], "ok")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.gate.exists())   # shape logging alone writes no verdict records

    def test_an_unkeyable_input_is_described_with_the_reason(self):
        manifest = self.manifest(records={"log_shapes": True})
        self.run_engine(self.event(tool_input={"file_path": str(self.root / "README.md"), "limit": 1.5}), manifest)
        self.assertEqual(json.loads((self.state / "hook-input-shapes.jsonl").read_text().splitlines()[0])["keyed"], "number")

    def test_unknown_notification_keys_would_be_noticed_by_name(self):
        manifest = self.manifest(records={"log_shapes": True})
        event = self.event()
        event["request_id"] = "SECRET-ID"
        self.run_engine(event, manifest)
        line = json.loads((self.state / "hook-input-shapes.jsonl").read_text().splitlines()[0])
        self.assertIn("request_id", line["keys"])
        self.assertNotIn("SECRET-ID", json.dumps(line))

    def test_nothing_is_logged_without_a_trusted_state_folder(self):
        completed = self.run_engine(self.event(), self.manifest(records={"log_shapes": True}), state=None)
        self.assertEqual(json.loads(completed.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")
        self.assertFalse((self.state / "hook-input-shapes.jsonl").exists())


class ManifestTests(RecordCase):
    def test_a_manifest_with_the_new_section_is_still_valid_and_one_with_another_unknown_key_is_still_refused(self):
        good = self.run_engine(self.event(), self.manifest(records=ENABLED))
        self.assertEqual(json.loads(good.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")
        data = json.loads(self.manifest(records=ENABLED).read_text())
        data["something_else"] = {}
        path = self.scratch / "bad.json"
        path.write_text(json.dumps(data))
        bad = self.run_engine(self.event(), path)
        self.assertNotEqual(bad.stdout.strip() and json.loads(bad.stdout)["hookSpecificOutput"]["decision"]["behavior"], "allow")


if __name__ == "__main__":
    unittest.main()
