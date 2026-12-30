#!/usr/bin/env python3
"""Tests for the whole-turn page cut (Mètsàtron's pi-context-paging design).

The cut drops whole old turns from the loaded chain in one move, leaves one
orientation note as the new chain root, keeps every source record on disk and
archives every paged turn and paged human block byte-exact first.  These tests
pin the properties claude-warm gates on: the loader starts at the note, the
loaded set is exactly note + kept turns, no tool call is split from its result,
every paged human word is in the index unchanged, and only the declared record
changes identity.

Run: python3 test-offline-compact-page.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[5]
MODULE_PATH = ROOT / "all/.local/lib/dotcortex/offline_compact.py"


def load_module():
    spec = importlib.util.spec_from_file_location("offline_compact_page", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


oc = load_module()
SESSION = str(uuid.uuid4())


def build(path: Path, turns: int = 12, chars: int = 4000) -> list[dict]:
    """Each turn: human text, assistant tool_use, user tool_result, assistant text."""
    rows: list[dict] = []
    previous = None

    def add(kind, content, **extra):
        nonlocal previous
        uid = str(uuid.uuid4())
        row = {"type": kind, "uuid": uid, "parentUuid": previous, "sessionId": SESSION,
               "timestamp": "2026-12-04T00:%02d:00Z" % (len(rows) % 60),
               "message": {"role": kind, "content": content}}
        row.update(extra)
        rows.append(row)
        previous = uid
        return uid

    for n in range(turns):
        add("user", [{"type": "text", "text": "human turn %d: please do task %d %s" % (n, n, "w " * 40)}])
        tool_id = "toolu_%04d" % n
        add("assistant", [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": {"command": "echo %d" % n}}])
        add("user", [{"type": "tool_result", "tool_use_id": tool_id, "content": "out " * (chars // 4)}])
        add("assistant", [{"type": "text", "text": "assistant turn %d done %s" % (n, "z " * 200)}])
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return rows


class PageCutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.source = self.dir / "source.jsonl"
        self.rows = build(self.source)

    def tearDown(self):
        self.tmp.cleanup()

    def cut(self, **kwargs):
        options = dict(ceiling_tokens=9000, harness={"harness_tokens": 1000},
                       fixed_overhead_tokens=2000, fill=0.5)
        options.update(kwargs)
        return oc.page_cut(self.source, self.dir / "out.jsonl", self.dir / "archive", **options)

    def test_cut_installs_note_as_root_and_keeps_every_record(self):
        result = self.cut()
        self.assertTrue(result.ok, result.reason)
        report = result.report
        self.assertTrue(report["loader_root_is_note"])
        self.assertTrue(report["loaded_set_matches"])
        self.assertTrue(report["ceiling_met"])
        out = oc.load_records(self.dir / "out.jsonl")
        self.assertEqual(len(out), len(self.rows) + 1)
        source_uuids = {r["uuid"] for r in self.rows}
        self.assertTrue(source_uuids <= {r["uuid"] for r in out})
        chain, _orphans = oc.main_chain(out)
        root = next(r for r in out if r["uuid"] == chain[-1])
        self.assertEqual(root.get(oc.PAGE_NOTE_MARK), 1)
        self.assertTrue(root["message"]["content"].startswith(oc.PAGE_NOTE_PREFIX))
        self.assertIsNone(root["parentUuid"])

    def test_kept_suffix_starts_at_a_human_turn_and_pairs_hold(self):
        result = self.cut()
        out = oc.load_records(self.dir / "out.jsonl")
        chain, _orphans = oc.main_chain(out)
        by_uuid = {r["uuid"]: r for r in out}
        resume = [by_uuid[u] for u in reversed(chain)]
        self.assertTrue(oc.is_page_turn_start(resume[1]))
        uses, results = set(), set()
        for record in resume:
            for part in record["message"]["content"] if isinstance(record["message"]["content"], list) else []:
                if part.get("type") == "tool_use":
                    uses.add(part["id"])
                if part.get("type") == "tool_result":
                    results.add(part["tool_use_id"])
        self.assertEqual(uses, results)
        self.assertGreater(result.report["paged_turns"], 0)

    def test_every_paged_human_block_is_archived_byte_exact(self):
        result = self.cut()
        report = result.report
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(report["human_relocation_mismatch"], [])
        self.assertEqual(set(report["human_words_changed_keys"]), set(report["human_blocks_relocated_keys"]))
        index = oc.ElisionIndex(self.dir / "archive")
        try:
            first_human = self.rows[0]
            key = "{}:0".format(first_human["uuid"])
            self.assertEqual(index.body(key), first_human["message"]["content"][0]["text"])
        finally:
            index.close()

    def test_only_the_declared_record_changes_identity(self):
        result = self.cut()
        report = result.report
        self.assertTrue(report["identity_preserved"])
        changes = report["identity_declared_changes"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0][0], report["page_cut_turn_uuid"])
        self.assertEqual(changes[0][-1], report["page_note_uuid"])

    def test_under_the_ceiling_is_not_needed(self):
        result = self.cut(ceiling_tokens=10_000_000)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "no-elision-needed")
        self.assertFalse((self.dir / "out.jsonl").exists())

    def test_a_second_cut_pages_the_first_note(self):
        first = self.cut()
        self.assertTrue(first.ok, first.reason)
        again = self.dir / "again"
        again.mkdir()
        result = oc.page_cut(self.dir / "out.jsonl", again / "out.jsonl", again / "archive",
                             ceiling_tokens=3500, harness={"harness_tokens": 1000},
                             fixed_overhead_tokens=2000, fill=0.3)
        self.assertTrue(result.ok, result.reason)
        out = oc.load_records(again / "out.jsonl")
        chain, _orphans = oc.main_chain(out)
        notes = [u for u in chain if next(r for r in out if r["uuid"] == u).get(oc.PAGE_NOTE_MARK)]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0], result.report["page_note_uuid"])


    def turn_start_uuids(self):
        return [r["uuid"] for r in self.rows if oc.is_page_turn_start(r)]

    def resume_order(self, path):
        out = oc.load_records(path)
        chain, _orphans = oc.main_chain(out)
        by_uuid = {r["uuid"]: r for r in out}
        return [by_uuid[u] for u in reversed(chain)]

    def test_a_pinned_old_turn_survives_the_cut_whole(self):
        starts = self.turn_start_uuids()
        pinned = starts[1]
        result = self.cut(pinned_uuids=[pinned], ceiling_tokens=14000)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.report["pins_kept"], 1)
        resume = self.resume_order(self.dir / "out.jsonl")
        uuids = [r["uuid"] for r in resume]
        self.assertEqual(resume[0].get(oc.PAGE_NOTE_MARK), 1)
        self.assertEqual(uuids[1], pinned)  # the pin sits right under the note
        turn = [r["uuid"] for r in self.rows[4:8]]
        self.assertEqual(uuids[1:5], turn)  # the whole turn, in order
        self.assertNotIn(starts[2], uuids)  # the turn after the pin was paged
        self.assertIn("Pinned turns kept", resume[0]["message"]["content"])
        uses, results = set(), set()
        for record in resume:
            for part in record["message"]["content"] if isinstance(record["message"]["content"], list) else []:
                if part.get("type") == "tool_use":
                    uses.add(part["id"])
                if part.get("type") == "tool_result":
                    results.add(part["tool_use_id"])
        self.assertEqual(uses, results)
        self.assertTrue(result.report["identity_preserved"])
        self.assertEqual(len(result.report["identity_declared_changes"]), 2)

    def test_the_oldest_pin_goes_first_when_pins_do_not_all_fit(self):
        starts = self.turn_start_uuids()
        result = self.cut(pinned_uuids=[starts[0], starts[2]], ceiling_tokens=11500, fill=0.6)
        self.assertTrue(result.ok, result.reason)
        uuids = [r["uuid"] for r in self.resume_order(self.dir / "out.jsonl")]
        self.assertIn(starts[2], uuids)
        self.assertNotIn(starts[0], uuids)
        self.assertGreaterEqual(result.report["pins_dropped_no_room"], 1)

    def test_a_pinned_turn_beats_a_newer_unpinned_turn(self):
        starts = self.turn_start_uuids()
        result = self.cut(pinned_uuids=[starts[3]], ceiling_tokens=11500, fill=0.6)
        self.assertTrue(result.ok, result.reason)
        uuids = [r["uuid"] for r in self.resume_order(self.dir / "out.jsonl")]
        self.assertIn(starts[3], uuids)
        self.assertNotIn(starts[4], uuids)

    def test_unknown_pins_are_reported_not_fatal(self):
        result = self.cut(pinned_uuids=["not-a-turn"])
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.report["pins_unknown"], ["not-a-turn"])

    def test_pin_store_round_trip(self):
        sid = str(uuid.uuid4())
        root = self.dir / "pins"
        oc.save_pins(sid, [{"uuid": "abc", "label": "x"}], root)
        self.assertEqual(oc.load_pins(sid, root), ["abc"])
        self.assertEqual(oc.load_pins(str(uuid.uuid4()), root), [])
        self.assertEqual(oc.load_pins("not-a-uuid", root), [])


    def test_scratch_pad_facts_ride_the_note_word_for_word(self):
        facts = ["Steve's site lives in /opt/docker/site-lightwizard", "the invoice draft is Invoices.md line 40"]
        result = self.cut(facts=facts)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.report["scratch_pad_facts"], 2)
        note = self.resume_order(self.dir / "out.jsonl")[0]["message"]["content"]
        for fact in facts:
            self.assertIn("  - " + fact, note)

    def test_scratch_pad_keeps_the_newest_facts_when_over_the_cap(self):
        facts = ["old fact %d %s" % (n, "x" * 900) for n in range(10)]
        result = self.cut(facts=facts, ceiling_tokens=12000)
        self.assertTrue(result.ok, result.reason)
        note = self.resume_order(self.dir / "out.jsonl")[0]["message"]["content"]
        self.assertIn("old fact 9 ", note)
        self.assertNotIn("old fact 0 ", note)
        self.assertIn("older facts did not fit", note)

    def test_fact_store_keeps_pins_and_facts_apart(self):
        sid = str(uuid.uuid4())
        root = self.dir / "store"
        oc.save_pins(sid, [{"uuid": "abc"}], root)
        store = oc.load_store(sid, root)
        store["facts"].append({"text": "a fact"})
        oc.save_store(sid, store, root)
        oc.save_pins(sid, [{"uuid": "def"}], root)
        self.assertEqual(oc.load_pins(sid, root), ["def"])
        self.assertEqual(oc.load_facts(sid, root), ["a fact"])


    # ---- index fold (strategy "index", Telegram 13057) ----
    def fold(self, **kwargs):
        options = dict(ceiling_tokens=9000, harness={"harness_tokens": 1000}, fixed_overhead_tokens=2000, fill=0.5)
        options.update(kwargs)
        return oc.index_fold(self.source, self.dir / "fold.jsonl", self.dir / "fold-archive", **options)

    def test_index_fold_keeps_conversation_and_drops_tool_calls(self):
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertTrue(result.ok, result.reason)
        resume = self.resume_order(self.dir / "fold.jsonl")
        self.assertTrue(resume[0]["message"]["content"].startswith(oc.INDEX_NOTE_PREFIX))
        body = resume[1:]
        last_turn = {r["uuid"] for r in self.rows[-4:]}
        for record in body:
            if record["uuid"] in last_turn:
                continue  # the newest turn stays whole
            kinds = {p.get("type") for p in record["message"]["content"]} if isinstance(record["message"]["content"], list) else {"text"}
            self.assertNotIn("tool_use", kinds)
            self.assertNotIn("tool_result", kinds)
        humans = [r for r in body if r["type"] == "user" and r["uuid"] not in last_turn]
        self.assertGreater(len(humans), 8)  # conversation reaches past the eight recent turns
        self.assertTrue(result.report["tool_pairs_intact"])
        self.assertTrue(result.report["loaded_set_matches"])

    def test_index_fold_indexes_the_whole_session(self):
        result = self.fold()
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(result.report["turns_in_session_indexed"], 12)
        index = oc.ElisionIndex(self.dir / "fold-archive")
        try:
            newest = self.rows[-4]
            self.assertIsNotNone(index.body("turn-" + newest["uuid"][:8]))  # even turns still in context
        finally:
            index.close()

    def test_index_fold_keeps_up_to_eight_recent_turns_and_fewer_under_pressure(self):
        roomy = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertEqual(roomy.report["recent_turns_kept"], 8)
        tight = oc.index_fold(self.source, self.dir / "t.jsonl", self.dir / "t-arch", ceiling_tokens=5200,
                              harness={"harness_tokens": 1000}, fixed_overhead_tokens=2000, fill=0.5)
        self.assertLess(tight.report["recent_turns_kept"], 8)

    def test_index_fold_prefers_pins_and_folds_the_oldest_pin_first(self):
        starts = self.turn_start_uuids()
        result = self.fold(pinned_uuids=[starts[0], starts[1]], ceiling_tokens=6250, fill=0.6)
        self.assertTrue(result.ok, result.reason)
        uuids = {r["uuid"] for r in self.resume_order(self.dir / "fold.jsonl")}
        self.assertEqual(result.report["pins_kept"], 1)
        self.assertIn(starts[1], uuids)      # the newer pin stays
        self.assertNotIn(starts[0], uuids)   # the oldest pin folds first
        self.assertNotIn(starts[9], uuids)   # and a pin beats newer unpinned turns

    def test_index_fold_archives_every_dropped_human_block(self):
        result = self.fold()
        self.assertEqual(result.report["human_relocation_missing"], [])
        self.assertEqual(result.report["human_relocation_mismatch"], [])
        self.assertTrue(result.report["identity_preserved"])

    def end_on_answered_reply_tool(self):
        """Bunta's MUST FIX 1: a Telegram/MailCortex turn ends with an answered reply TOOL call."""
        rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        rows = rows[:-1]  # drop the closing assistant text of the newest turn
        previous = rows[-1]["uuid"]
        for kind, content in (
            ("assistant", [{"type": "tool_use", "id": "toolu_reply", "name": "mcp__plugin_telegram_telegram__reply",
                            "input": {"chat_id": "1", "text": "done"}}]),
            ("user", [{"type": "tool_result", "tool_use_id": "toolu_reply", "content": "sent (id: 1)"}]),
        ):
            uid = str(uuid.uuid4())
            rows.append({"type": kind, "uuid": uid, "parentUuid": previous, "sessionId": SESSION,
                         "timestamp": "2026-12-04T01:00:00Z", "message": {"role": kind, "content": content}})
            previous = uid
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def test_index_fold_a_turn_closed_by_an_answered_reply_tool_is_not_in_flight(self):
        self.end_on_answered_reply_tool()
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertTrue(result.ok, result.reason)
        self.assertFalse(result.report["newest_turn_in_flight"])
        # it still ends on the agent's answered reply, never on the bare prompt
        self.assertEqual(result.report["closing_tail_records"], 2)
        tail = self.resume_order(self.dir / "fold.jsonl")[-2:]
        self.assertEqual(tail[0]["message"]["content"][0]["id"], "toolu_reply")
        self.assertEqual(tail[1]["message"]["content"][0]["tool_use_id"], "toolu_reply")

    def test_index_fold_an_unanswered_tool_call_is_still_in_flight(self):
        rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        rows = rows[:-2]  # the newest turn stops at its tool_use: no result yet
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertTrue(result.report["newest_turn_in_flight"])

    def test_index_fold_drops_a_call_whose_result_is_off_chain(self):
        """MUST PROVE 3 kept: an off-chain tool_result never counts as loaded.  The
        page therefore leaves its call out (it stays in the index) instead of
        refusing the whole compaction."""
        rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        # The NEWEST turn stays whole (kept); make ITS tool_result off-chain.
        # rows: 44 human, 45 tool_use (toolu_0011), 46 tool_result, 47 assistant.
        result_row = rows[46]
        self.assertEqual(result_row["message"]["content"][0]["type"], "tool_result")
        self.assertEqual(result_row["message"]["content"][0]["tool_use_id"], "toolu_0011")
        # Take the result OFF the chain without breaking the chain walk: the leaf
        # (rows[47]) is re-parented directly onto the tool_use (rows[45]), and the
        # result (rows[46]) hangs off the turn-0 human.  Chain runs ...44,45,47;
        # toolu_0011's call is on-chain, its answer is off-chain.
        rows[47]["parentUuid"] = rows[45]["uuid"]
        result_row["parentUuid"] = rows[1]["uuid"]
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        result = self.fold(ceiling_tokens=1500, fill=0.9)
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(result.report["tool_pairs_intact"])
        self.assertEqual(result.report["stranded_calls_dropped"], 1)
        out = [json.loads(line) for line in (self.dir / "fold.jsonl").read_text().splitlines()]
        chain, _orphans = oc.main_chain(out)
        on_chain = set(chain)
        loaded = json.dumps([r.get("message") for r in out if r.get("uuid") in on_chain])
        self.assertTrue(on_chain)
        self.assertNotIn("toolu_0011", loaded)
        # The rest of the newest turn survives the gap: prompt and final reply.
        self.assertIn(rows[44]["uuid"], on_chain)
        self.assertIn(rows[47]["uuid"], on_chain)

    def test_index_fold_still_refuses_a_kept_result_whose_call_is_cut_away(self):
        """The strict lock stays red where the drop does not reach: two parallel
        calls, the first answered after the second was issued.  The kept tail
        starts at the open call and would carry the other call's result alone."""
        rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        use, result_row = rows[45], rows[46]

        def call(base, uuid, parent, call_id, message_id):
            row = json.loads(json.dumps(base))
            row["uuid"], row["parentUuid"] = uuid, parent
            row["message"]["id"] = message_id
            row["message"]["content"][0]["id"] = call_id
            return row

        first = call(use, "par-a", rows[44]["uuid"], "toolu_par_a", "msg_par_a")
        second = call(use, "par-b", "par-a", "toolu_par_b", "msg_par_b")
        answer = json.loads(json.dumps(result_row))
        answer["uuid"], answer["parentUuid"] = "par-a-result", "par-b"
        answer["message"]["content"][0]["tool_use_id"] = "toolu_par_a"
        rows = rows[:45] + [first, second, answer]
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "page-splits-tool-pair")

    def add_snapshot(self, after, marker="stale-memory"):
        """A stored system prompt in the chain behind row ``after``, as the CLI writes it."""
        rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        uid = str(uuid.uuid4())
        snap = {"type": "attachment", "uuid": uid, "parentUuid": rows[after]["uuid"], "sessionId": SESSION,
                "timestamp": rows[after]["timestamp"],
                "attachment": {"type": "prompt_snapshot", "systemPrompt": [(marker + " ") * 4000]}}
        for row in rows:
            if row.get("parentUuid") == rows[after]["uuid"]:
                row["parentUuid"] = uid
        rows.insert(after + 1, snap)
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return uid

    def loaded_tokens(self, path):
        records = oc.load_records(path)
        chain, orphans = oc.main_chain(records)
        view = oc.loader_visible_positions(records, chain, {o["position"] for o in orphans})
        return oc.estimate_tokens(sum(
            oc.all_text(records[p]) + oc.attachment_chars(records[p]) for p in view.positions))

    def assert_no_dangling_parent(self, path):
        records = oc.load_records(path)
        known = {r.get("uuid") for r in records}
        self.assertEqual([r for r in records if r.get("parentUuid") and r["parentUuid"] not in known], [])

    def test_index_fold_removes_every_stored_system_prompt(self):
        self.add_snapshot(44)  # newest turn
        self.add_snapshot(4)   # an old turn
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertTrue(result.ok, result.reason)
        out = self.dir / "fold.jsonl"
        self.assertNotIn("stale-memory", out.read_text(encoding="utf-8"))
        self.assertIn("stale-memory", self.source.read_text(encoding="utf-8"))
        self.assertEqual(
            (result.report["snapshot_records_removed"], result.report["snapshot_records_retained"]), (2, 0))
        self.assertEqual(result.report["est_tokens_after"], self.loaded_tokens(out))
        self.assertTrue(result.report["identity_preserved"])
        self.assertTrue(result.report["loaded_set_matches"])
        self.assert_no_dangling_parent(out)

    def test_index_fold_removes_a_stored_system_prompt_from_an_in_flight_tail(self):
        rows = [json.loads(line) for line in self.source.read_text().splitlines()][:-2]
        self.source.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        self.add_snapshot(len(rows) - 1)
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertTrue(result.ok, result.reason)
        self.assertNotIn("stale-memory", (self.dir / "fold.jsonl").read_text(encoding="utf-8"))
        self.assert_no_dangling_parent(self.dir / "fold.jsonl")

    def test_index_fold_keeps_a_stored_prompt_the_native_boundary_names(self):
        rows = [json.loads(line) for line in self.source.read_text().splitlines()]
        snap, boundary, summary = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        base = {"sessionId": SESSION, "timestamp": "2026-12-04T00:00:00Z"}
        head = [
            base | {"type": "attachment", "uuid": snap, "parentUuid": None,
                    "attachment": {"type": "prompt_snapshot", "systemPrompt": ["named-memory " * 4000]}},
            base | {"type": "system", "subtype": "compact_boundary", "uuid": boundary, "parentUuid": None,
                    "compactMetadata": {"preservedMessages": {
                        "uuids": [], "allUuids": [snap], "anchorUuid": summary}}},
            base | {"type": "user", "uuid": summary, "parentUuid": boundary,
                    "message": {"role": "user", "content": "summary of earlier work"}},
        ]
        rows[0]["parentUuid"] = summary
        self.source.write_text("".join(json.dumps(r) + "\n" for r in head + rows), encoding="utf-8")
        result = self.fold(ceiling_tokens=15000, fill=0.9)
        self.assertTrue(result.ok, result.reason)
        out = self.dir / "fold.jsonl"
        self.assertIn("named-memory", out.read_text(encoding="utf-8"))
        self.assertEqual(result.report["snapshot_records_retained"], 1)
        self.assertEqual(result.report["est_tokens_after"], self.loaded_tokens(out))
        self.assertLess(result.report["est_tokens_after"], 12000)  # the named prompt is not loaded

    def test_warm_seat_startup_fold_removes_the_stored_system_prompt(self):
        self.add_snapshot(44)
        outcome, owner, project, events = self.startup(
            _load_main_idle_checkpoint=lambda source, sid: {"anchor": 0.0})
        self.assertEqual(outcome, "compacted", events)
        installed = project / f"{owner.session_override}.jsonl"
        self.assertNotIn("stale-memory", installed.read_text(encoding="utf-8"))
        self.assert_no_dangling_parent(installed)

    startup_strategy = "index"

    def startup(self, **changes):
        """A fresh supervisor resuming self.source, before it launches anything."""
        spec = importlib.util.spec_from_file_location(
            "compaction_settings_startup", Path(oc.__file__).with_name("compaction_settings.py"))
        settings = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(settings)
        sid, project = str(uuid.uuid4()), self.dir / "projects" / "seat"
        project.mkdir(parents=True)
        session = project / f"{sid}.jsonl"
        session.write_bytes(self.source.read_bytes())
        work = self.dir / "work"
        work.mkdir()
        events = []
        owner = SimpleNamespace(
            argv=["--model", "x", "--resume", sid], enabled=True, session_override=None,
            offline_compact_stage=None, compact_projects_dir=self.dir / "projects",
            offline_compact_ceiling=3000, offline_compact_chars_per_token=4.0, cache_idle_seconds=3300,
            harness_baseline=lambda: {"harness_tokens": 100}, fixed_overhead_tokens=lambda: 200,
            _compaction_workdir=lambda: work,
            _guard_offline=lambda stage, **f: events.append((stage, f)),
            _guard_log=lambda event, **f: events.append((event, f)))
        for key, value in changes.items():
            setattr(owner, key, value)
        before = session.read_bytes()
        outcome = settings.startup_compact(owner, oc, strategy=self.startup_strategy)
        self.assertEqual(session.read_bytes(), before)  # the resumed file is never changed
        return outcome, owner, project, events

    def test_startup_folds_a_large_cold_resume_before_any_turn(self):
        outcome, owner, project, events = self.startup()
        self.assertEqual(outcome, "compacted", events)
        installed = project / f"{owner.session_override}.jsonl"
        self.assertTrue(installed.is_file())
        records = oc.load_records(installed)
        self.assertLess(len(oc.parent_chain(records)), len(oc.parent_chain(oc.load_records(self.source))))
        self.assertIsNone(owner.offline_compact_stage)  # later passes are not "already-running"

    def test_startup_leaves_a_small_or_warm_resume_alone(self):
        outcome, owner, project, _events = self.startup(offline_compact_ceiling=10_000_000)
        self.assertEqual((outcome, owner.session_override), ("small", None))
        self.assertEqual(len(list(project.glob("*.jsonl"))), 1)

    def test_startup_leaves_a_seat_on_another_strategy_alone(self):
        for strategy in ("fold", "page"):
            self.startup_strategy = strategy
            self.dir = Path(tempfile.mkdtemp(dir=self.dir))
            outcome, owner, project, events = self.startup()
            self.assertEqual((outcome, owner.session_override, events), ("not-applicable", None, []), strategy)
            self.assertEqual(len(list(project.glob("*.jsonl"))), 1)

    def test_startup_refuses_aloud_on_a_misspelt_strategy(self):
        self.startup_strategy = None
        outcome, owner, project, events = self.startup()
        self.assertEqual((outcome, owner.session_override), ("failed", None))
        self.assertEqual(events[-1], ("failed", {"at": "startup", "reason": "unknown-strategy"}))
        self.assertEqual(len(list(project.glob("*.jsonl"))), 1)

    def test_startup_failure_is_logged_and_changes_nothing(self):
        broken = SimpleNamespace(
            load_records=oc.load_records, parent_chain=oc.parent_chain, load_pins=lambda s: None,
            load_facts=lambda s: None,
            index_fold=lambda *a, **k: oc.CompactResult(False, "source-unreadable", {}))
        sid_events = []
        spec = importlib.util.spec_from_file_location(
            "compaction_settings_startup_fail", Path(oc.__file__).with_name("compaction_settings.py"))
        settings = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(settings)
        sid, project = str(uuid.uuid4()), self.dir / "p2" / "seat"
        project.mkdir(parents=True)
        (project / f"{sid}.jsonl").write_bytes(self.source.read_bytes())
        owner = SimpleNamespace(
            argv=["--resume=" + sid], enabled=True, session_override=None, offline_compact_stage=None,
            compact_projects_dir=self.dir / "p2", offline_compact_ceiling=3000,
            offline_compact_chars_per_token=4.0, cache_idle_seconds=3300,
            harness_baseline=dict, fixed_overhead_tokens=lambda: None, _compaction_workdir=lambda: self.dir,
            _guard_offline=lambda stage, **f: sid_events.append((stage, f)), _guard_log=lambda *a, **f: None)
        self.assertEqual(settings.startup_compact(owner, broken, strategy="index"), "failed")
        self.assertIsNone(owner.session_override)
        self.assertEqual(sid_events[-1], ("failed", {"at": "startup", "reason": "source-unreadable"}))
        self.assertEqual(len(list(project.glob("*.jsonl"))), 1)

    def test_unknown_compaction_strategy_fails_loud_instead_of_falling_back(self):
        """Bunta's MUST FIX 2: a typo must not silently select the newest path."""
        import importlib.machinery
        warm_path = MODULE_PATH.parents[2] / "bin" / "claude-warm"
        old = os.environ.get("CLAUDE_IDLE_COMPACT_STRATEGY")
        try:
            for raw, expected in (("indx", None), ("", "index"), ("Fold", "fold"), ("page", "page")):
                os.environ["CLAUDE_IDLE_COMPACT_STRATEGY"] = raw
                loader = importlib.machinery.SourceFileLoader("claude_warm_strategy_%s" % (raw or "empty"), str(warm_path))
                spec = importlib.util.spec_from_loader(loader.name, loader)
                warm = importlib.util.module_from_spec(spec)
                loader.exec_module(warm)
                self.assertEqual(warm.OFFLINE_COMPACT_STRATEGY, expected, raw)
                if expected is None:
                    self.assertIn("indx", warm.OFFLINE_COMPACT_STRATEGY_ERROR)
        finally:
            if old is None:
                os.environ.pop("CLAUDE_IDLE_COMPACT_STRATEGY", None)
            else:
                os.environ["CLAUDE_IDLE_COMPACT_STRATEGY"] = old

    def test_refuses_existing_output_and_symlinked_source(self):
        (self.dir / "out.jsonl").write_text("")
        self.assertEqual(self.cut().reason, "out-exists")
        link = self.dir / "link.jsonl"
        link.symlink_to(self.source)
        result = oc.page_cut(link, self.dir / "o2.jsonl", self.dir / "a2", ceiling_tokens=9000)
        self.assertEqual(result.reason, "source-not-regular-file")


if __name__ == "__main__":
    unittest.main(verbosity=2)
