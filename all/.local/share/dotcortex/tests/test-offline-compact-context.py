#!/usr/bin/env python3
"""Orphan-tolerant chain, context-only accounting, string-content folding.

Each test is built from the real 17 Nov 4d8d0ba3 failure shapes: a trailing
orphan fragment, logging-mod records that carry a message, and whole-string
records (native summaries and channel messages).

Run: python3 test-offline-compact-context.py
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

MODULE = Path(__file__).resolve().parents[5] / "all/.local/lib/dotcortex/offline_compact.py"
SUMMARY_HEAD = "This session is being continued from a previous conversation that ran out of context. "
SUMMARY = SUMMARY_HEAD + "x" * 3000
OLD_SUMMARY = SUMMARY_HEAD + "o" * 3000


def load():
    loader = importlib.machinery.SourceFileLoader("offline_compact_ctx", str(MODULE))
    spec = importlib.util.spec_from_loader("offline_compact_ctx", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["offline_compact_ctx"] = module
    loader.exec_module(module)
    return module


oc = load()


def record(kind, role, content, parent, **extra):
    row = {
        "type": kind,
        "uuid": str(uuid.uuid4()),
        "parentUuid": parent,
        "message": {"role": role, "content": content},
    }
    row.update(extra)
    return row


def chain_rows(older_summary=False, newest_summary=True, length=12):
    rows = []
    parent = None
    if older_summary:
        rows.append(record("user", "user", OLD_SUMMARY, parent))
        parent = rows[-1]["uuid"]
    if newest_summary:
        rows.append(record("user", "user", SUMMARY, parent))
        parent = rows[-1]["uuid"]
    for index in range(length):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append(record(role, role, [{"type": "text", "text": "turn %d " % index + "w" * 500}], parent))
        parent = rows[-1]["uuid"]
    return rows


def human_prose_rows(turns=6, human_chars=3000):
    """User records carry ONE big text block (his words); assistant records
    carry only a short reply (below stub_over_chars, never folded), so the
    only blocks that relocate are human ones."""
    rows = []
    parent = None
    for index in range(turns):
        role = "user" if index % 2 == 0 else "assistant"
        if role == "user":
            content = [{"type": "text", "text": "operator words %d: " % index + "h" * human_chars}]
        else:
            content = [{"type": "text", "text": "reply %d" % index}]
        rows.append(record(role, role, content, parent))
        parent = rows[-1]["uuid"]
    return rows


def human_prose_rows_leading_image(turns=6, human_chars=3000):
    """Round 6 nit: same as human_prose_rows, but every user record carries a
    NON-TEXT part (an image) BEFORE its text block, so the text sits at
    content-list index 1 while a text-only block counter would say 0.  The
    changed-key set (content-list index) and the relocated hkey (the write
    loop's block index) must still name the SAME key."""
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "a" * 64}}
    rows = []
    parent = None
    for index in range(turns):
        role = "user" if index % 2 == 0 else "assistant"
        if role == "user":
            content = [image, {"type": "text", "text": "operator words %d: " % index + "h" * human_chars}]
        else:
            content = [{"type": "text", "text": "reply %d" % index}]
        rows.append(record(role, role, content, parent))
        parent = rows[-1]["uuid"]
    return rows


def boundary_rows(pre=6, post=6, pre_chars=60_000, post_chars=2_000, metadata=None):
    """A native compact_boundary transcript: big pre-boundary tool output, a small post-boundary tail.

    Returns (rows, boundary_position).  The boundary is a system record in the
    main chain, exactly as Claude Code writes it after a native compaction.
    """
    rows = []
    parent = None
    for index in range(pre):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append(
            record(
                role,
                role,
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "pre%d" % index,
                        "content": "pre %d " % index + "p" * pre_chars,
                    }
                ],
                parent,
            )
        )
        parent = rows[-1]["uuid"]
    boundary = {
        "type": "system",
        "subtype": "compact_boundary",
        "uuid": str(uuid.uuid4()),
        "parentUuid": parent,
    }
    if metadata is not None:
        boundary["compactMetadata"] = metadata
    rows.append(boundary)
    boundary_position = len(rows) - 1
    parent = boundary["uuid"]
    for index in range(post):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append(
            record(
                role,
                role,
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": "post%d" % index,
                        "content": "post %d " % index + "q" * post_chars,
                    }
                ],
                parent,
            )
        )
        parent = rows[-1]["uuid"]
    return rows, boundary_position


def boundary_of(rows):
    return next(row for row in rows if row.get("subtype") == "compact_boundary")


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    runs = 0

    def run_compact(self, rows, **kwargs):
        self.runs += 1
        source = self.dir / "src{}.jsonl".format(self.runs)
        source.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        out = self.dir / "out{}.jsonl".format(self.runs)
        archive = self.dir / "arch{}".format(self.runs)
        # A small ceiling forces elision: the engine only folds what it must.
        params = dict(
            ceiling_tokens=1500,
            harness={"harness_tokens": 1000},
            keep_recent_records=2,
            stub_over_chars=300,
            fold_prose=True,
            group_pointers=False,
            pointer_source=str(source),
        )
        params.update(kwargs)
        result = oc.compact(source, out, archive, **params)
        written = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()] if out.exists() else []
        return result, written

    def test_trailing_orphan_is_reported_excluded_and_chain_unchanged(self):
        rows = chain_rows()
        real = len(rows)
        rows.append(record("user", "user", "orphan one", "does-not-exist"))
        rows.append(record("system", None, "orphan two", "does-not-exist"))
        result, written = self.run_compact(rows)
        report = result.report
        self.assertEqual(report["chain_length"], real)
        self.assertEqual(report["chain_length_after"], real)
        self.assertEqual(report["orphan_count"], 2)
        self.assertTrue(all(item["excluded"] for item in report["orphans_excluded"]))
        self.assertEqual({item["parentUuid"] for item in report["orphans_excluded"]}, {"does-not-exist"})
        self.assertEqual(len(written), real)
        self.assertNotIn("orphan one", json.dumps(written))

    def test_no_complete_chain_is_still_refused(self):
        rows = [record("user", "user", "a", "missing-1"), record("assistant", "assistant", "b", "missing-2")]
        result, _ = self.run_compact(rows)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "chain-broken-before")

    def test_source_with_a_healthy_chain_reports_no_orphans(self):
        result, _ = self.run_compact(chain_rows())
        self.assertEqual(result.report["orphan_count"], 0)

    def test_logging_records_are_not_counted_and_carry_no_stub(self):
        rows = chain_rows()
        blob = record("api-request-blob", "user", "B" * 200_000, None)
        blob.pop("uuid")
        rows.insert(3, blob)
        plain, _ = self.run_compact(chain_rows())
        mixed, written = self.run_compact(rows)
        self.assertEqual(mixed.report["est_tokens_before"], plain.report["est_tokens_before"])
        self.assertEqual(mixed.report["non_context_records_excluded"], 1)
        self.assertEqual(mixed.report["index_unreadable_records"], [])
        blobs = [row for row in written if row.get("type") == "api-request-blob"]
        self.assertEqual(blobs[0]["message"]["content"], "B" * 200_000)

    def test_logging_record_quoting_a_stub_is_not_an_unreadable_stub(self):
        """A session that READ this engine's source carries the stub text inside
        an api-request-blob record the engine never rewrote. That quote is not a
        stub pointing at nothing, and it must not make the whole pass refuse
        with index-unreadable (found 2026-11-25 on the live 185 MB Auryn
        transcript: records 50811 and 52479 were exactly such quotes)."""
        rows = chain_rows()
        quote = record("api-request-blob", "user", "POINTER = '[elided 1,234 chars at line 5 of x.jsonl'", None)
        quote.pop("uuid")
        rows.insert(3, quote)
        result, written = self.run_compact(rows)
        self.assertEqual(result.report["index_unreadable_records"], [])
        self.assertNotEqual(result.reason, "index-unreadable")
        quoted = [row for row in written if row.get("type") == "api-request-blob"]
        self.assertEqual(quoted[0]["message"]["content"], quote["message"]["content"])

    def test_whole_string_record_folds_byte_exact_and_verifies(self):
        rows = chain_rows(newest_summary=False)
        big = "channel text " * 80
        rows.insert(2, record("user", "user", big, rows[1]["uuid"]))
        rows[3]["parentUuid"] = rows[2]["uuid"]
        result, written = self.run_compact(rows)
        report = result.report
        self.assertGreaterEqual(report["elided_blocks"], 1)
        self.assertEqual(report["pointer_mismatch_count"], 0)
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(report["human_relocation_mismatch"], [])
        # round 8: the record may carry an individual elision pointer, be the
        # head of a folded range (a "[folded ...]" range pointer), or be a range
        # member whose text now lives only in the index -- in every case the
        # text is gone from the working copy and byte-exact in the index
        self.assertNotIn(big, json.dumps(written))
        stubbed = [
            row for row in written
            if isinstance(row["message"]["content"], str)
            and ("elided" in row["message"]["content"] or "folded" in row["message"]["content"])
        ] or [row for row in written if "[folded" in json.dumps(row.get("message"))]
        self.assertTrue(stubbed)
        index = oc.ElisionIndex(Path(report["index_path"]))
        try:
            self.assertEqual(index.body("r2-s"), big)
        finally:
            index.close()

    def test_relocated_human_words_are_proven_byte_exact(self):
        """Operator ruling Telegram 10666: relocation-only is accepted, and the
        report proves it -- changed words == relocated blocks, nothing missing,
        nothing off by a single byte."""
        rows = human_prose_rows()
        result, written = self.run_compact(
            rows, ceiling_tokens=1000, harness={"harness_tokens": 0}
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["human_blocks_relocated"], 0)
        self.assertEqual(report["human_words_changed"], report["human_blocks_relocated"])
        # round 5: the changed and relocated blocks are reported as stable keys
        # (record uuid plus block index) and the two sets are EQUAL
        self.assertGreater(len(report["human_blocks_relocated_keys"]), 0)
        self.assertEqual(
            set(report["human_words_changed_keys"]), set(report["human_blocks_relocated_keys"])
        )
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(report["human_relocation_mismatch"], [])
        # the stub replaced his words in the working copy
        self.assertNotIn("operator words 0", json.dumps(written))

    def test_relocated_key_set_matches_when_a_non_text_part_precedes_the_text(self):
        """Round 6 nit (Bunta): the changed keys use the content-list index
        (operator_blocks_indexed) while the relocated hkey uses the write
        loop's block index.  With an image before the text in a user record
        those two numbering schemes differ (text-only 0 vs content-list 1),
        and the gate must still match EXACTLY -- every relocated key is a
        changed key, keyed at the content-list index."""
        rows = human_prose_rows_leading_image()
        result, written = self.run_compact(
            rows, ceiling_tokens=45_500, harness={"harness_tokens": 0}
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["human_blocks_relocated"], 0)
        changed = set(report["human_words_changed_keys"])
        relocated = set(report["human_blocks_relocated_keys"])
        self.assertGreater(len(relocated), 0)
        self.assertEqual(changed, relocated)
        # the text block sits AFTER the image: content-list index 1, so every
        # key must end in ":1" (a text-only index 0 would mismatch and refuse)
        self.assertTrue(relocated, "no relocated keys reported")
        self.assertTrue(all(key.endswith(":1") for key in relocated), sorted(relocated))
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(report["human_relocation_mismatch"], [])
        self.assertNotIn("operator words 0", json.dumps(written))

    def test_relocated_block_missing_from_the_index_refuses(self):
        rows = human_prose_rows()
        real_body = oc.ElisionIndex.body
        missing = set()

        def body_gone(self_index, key):
            text = real_body(self_index, key)
            if isinstance(text, str) and "operator words" in text:
                missing.add(key)
                return None
            return text

        oc.ElisionIndex.body = body_gone
        try:
            result, _written = self.run_compact(
                rows, ceiling_tokens=1000, harness={"harness_tokens": 0}
            )
        finally:
            oc.ElisionIndex.body = real_body
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "human-words-changed")
        self.assertTrue(missing)
        self.assertEqual(set(result.report["human_relocation_missing"]), missing)

    def test_index_body_one_byte_off_refuses(self):
        rows = human_prose_rows()
        real_body = oc.ElisionIndex.body
        lied = {}

        def body_lies(self_index, key):
            text = real_body(self_index, key)
            if isinstance(text, str) and "operator words" in text:
                if key not in lied:
                    lied[key] = text
                return text[:-1] + ("X" if text[-1] != "X" else "Y")
            return text

        oc.ElisionIndex.body = body_lies
        try:
            result, _written = self.run_compact(
                rows, ceiling_tokens=1000, harness={"harness_tokens": 0}
            )
        finally:
            oc.ElisionIndex.body = real_body
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "human-words-changed")
        self.assertTrue(lied)
        self.assertEqual(result.report["human_relocation_missing"], [])
        self.assertEqual(set(result.report["human_relocation_mismatch"]), set(lied))

    def test_newest_summary_stays_verbatim_and_older_one_folds(self):
        rows = chain_rows(older_summary=True, newest_summary=True)
        result, written = self.run_compact(rows)
        texts = [row["message"]["content"] for row in written if isinstance(row["message"]["content"], str)]
        self.assertIn(SUMMARY, texts)
        self.assertNotIn(OLD_SUMMARY, texts)
        self.assertEqual(result.report["pinned_summary_position"], 1)

    def test_a_logging_copy_of_the_summary_is_never_the_pinned_one(self):
        rows = chain_rows(newest_summary=True)
        copy = record("api-request-blob", "user", SUMMARY, None)
        copy.pop("uuid")
        rows.append(copy)
        result, _ = self.run_compact(rows)
        self.assertEqual(result.report["pinned_summary_position"], 0)

    def test_native_boundary_ceiling_is_judged_on_visible_records_only(self):
        """A native compact_boundary with huge pre-boundary records: the ceiling
        is judged on the post-boundary chain plus preserved records only."""
        rows, _boundary_position = boundary_rows(pre=6, post=6, pre_chars=60_000, post_chars=2_000)
        result, written = self.run_compact(rows, ceiling_tokens=50_000)
        report = result.report
        visible_chars = sum(len("post %d " % index) + 2_000 for index in range(6))
        whole_chars = visible_chars + sum(len("pre %d " % index) + 60_000 for index in range(6))
        # the loader view is the boundary record plus the six post-boundary records
        self.assertEqual(report["loader_visible_records"], 7)
        self.assertEqual(report["text_chars_before"], visible_chars)
        self.assertEqual(report["text_chars_whole_file_before"], whole_chars)
        self.assertEqual(report["est_tokens_before"], oc.estimate_tokens(visible_chars, 4.0))
        # only post-boundary records are elidable (keep_recent_records=2 of 13)
        self.assertEqual(report["elidable_candidates"], 4)
        # the pre-boundary bulk alone (360k chars) would breach any ceiling
        self.assertGreater(whole_chars, 300_000)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "no-elision-needed")
        self.assertTrue(report["ceiling_met"])
        self.assertLessEqual(report["total_reload_tokens"], 50_000)
        # pre-boundary records are still written out, un-elided and uncounted
        self.assertIn("p" * 60_000, json.dumps(written))

    def test_preserved_messages_are_counted_in_the_visible_view(self):
        rows, _ = boundary_rows(pre=4, post=3, pre_chars=100, post_chars=500)
        big1 = record(
            "user", "user",
            [{"type": "tool_result", "tool_use_id": "b1", "content": "B" * 5_000}],
            rows[0]["uuid"],
        )
        big2 = record(
            "user", "user",
            [{"type": "tool_result", "tool_use_id": "b2", "content": "C" * 5_000}],
            big1["uuid"],
        )
        rows.insert(2, big1)
        rows.insert(3, big2)
        boundary = boundary_of(rows)
        anchor = rows[rows.index(boundary) + 1]["uuid"]  # first post-boundary record
        boundary["compactMetadata"] = {
            "preservedMessages": {
                "anchorUuid": anchor,
                "uuids": [big1["uuid"], big2["uuid"]],
                "allUuids": [],
            }
        }
        result, _ = self.run_compact(rows, ceiling_tokens=1500)
        report = result.report
        post_chars = sum(len("post %d " % index) + 500 for index in range(3))
        pre_chars = sum(len("pre %d " % index) + 100 for index in range(4))
        # boundary + 3 post-boundary + the 2 preserved records
        self.assertEqual(report["loader_visible_records"], 6)
        self.assertEqual(report["text_chars_before"], post_chars + 10_000)
        self.assertEqual(report["text_chars_whole_file_before"], post_chars + 10_000 + pre_chars)
        # D1a: the preserved records are protected, so they may no longer be
        # elided to meet the ceiling -- the pass refuses rather than stubbing them
        self.assertIn(result.reason, (None, "ceiling-not-met"))
        self.assertFalse(report["ceiling_met"])
        self.assertEqual(report["loader_view_recheck"], "unchanged")

    def test_preserved_segment_is_counted_in_the_visible_view(self):
        rows, _ = boundary_rows(pre=4, post=3, pre_chars=100, post_chars=500)
        boundary = boundary_of(rows)
        anchor = rows[rows.index(boundary) + 1]["uuid"]
        boundary["compactMetadata"] = {
            "preservedSegment": {
                "headUuid": rows[0]["uuid"],
                "tailUuid": rows[3]["uuid"],
                "anchorUuid": anchor,
            }
        }
        result, _ = self.run_compact(rows, ceiling_tokens=50_000)
        report = result.report
        post_chars = sum(len("post %d " % index) + 500 for index in range(3))
        pre_chars = sum(len("pre %d " % index) + 100 for index in range(4))
        # boundary + 3 post-boundary + the 4 preserved segment records
        self.assertEqual(report["loader_visible_records"], 8)
        self.assertEqual(report["text_chars_before"], post_chars + pre_chars)
        self.assertTrue(report["ceiling_met"])
        self.assertIn(result.reason, (None, "no-elision-needed"))

    def test_an_inactive_side_branch_is_not_counted(self):
        rows, _ = boundary_rows(pre=4, post=4, pre_chars=100, post_chars=500)
        side = record(
            "user", "user",
            [{"type": "tool_result", "tool_use_id": "side", "content": "S" * 50_000}],
            rows[0]["uuid"],
            isSidechain=True,
        )
        rows.insert(3, side)
        result, written = self.run_compact(rows, ceiling_tokens=3000)
        report = result.report
        post_chars = sum(len("post %d " % index) + 500 for index in range(4))
        pre_chars = sum(len("pre %d " % index) + 100 for index in range(4))
        # boundary + 4 post-boundary records only; the side branch is not loaded
        self.assertEqual(report["loader_visible_records"], 5)
        self.assertEqual(report["text_chars_before"], post_chars)
        self.assertEqual(report["text_chars_whole_file_before"], post_chars + pre_chars + 50_000)
        # the side branch is never elided (eliding it would save nothing)
        self.assertIn("S" * 50_000, json.dumps(written))

    def test_a_sidechain_in_the_preserved_set_fails_the_loader_view(self):
        rows, _ = boundary_rows(pre=4, post=3, pre_chars=100, post_chars=500)
        boundary = boundary_of(rows)
        side = record(
            "user", "user",
            [{"type": "tool_result", "tool_use_id": "side", "content": "S" * 5_000}],
            rows[0]["uuid"],
            isSidechain=True,
        )
        rows.insert(3, side)
        anchor = rows[rows.index(boundary) + 1]["uuid"]
        boundary["compactMetadata"] = {
            "preservedMessages": {
                "anchorUuid": anchor,
                "uuids": [side["uuid"]],
                "allUuids": [],
            }
        }
        result, _ = self.run_compact(rows)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "loader-view-error")
        self.assertIn("sidechain", result.report["loader_view_error"])

    # -- D1a: protected records are never elided or dropped --------------------

    def test_a_preserved_ledger_attachment_is_never_dropped(self):
        """A ledger-type attachment that is a preserved UUID survives whole (D1a):
        dropping it would leave the boundary metadata naming a missing UUID."""
        rows, _ = boundary_rows(pre=3, post=3, pre_chars=100, post_chars=500)
        ledger = {
            "type": "attachment",
            "uuid": str(uuid.uuid4()),
            "parentUuid": rows[0]["uuid"],
            "attachment": {"type": "instructions", "content": "L" * 5_000},
        }
        rows.insert(2, ledger)
        boundary = boundary_of(rows)
        anchor = rows[rows.index(boundary) + 1]["uuid"]
        boundary["compactMetadata"] = {
            "preservedMessages": {"anchorUuid": anchor, "uuids": [ledger["uuid"]], "allUuids": []}
        }
        result, written = self.run_compact(rows, ceiling_tokens=50_000)
        report = result.report
        self.assertEqual(report["attachment_records_dropped"], 0)
        kept = [row for row in written if row.get("uuid") == ledger["uuid"]]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["attachment"]["content"], "L" * 5_000)
        self.assertEqual(report["loader_view_recheck"], "unchanged")
        self.assertIn(result.reason, (None, "no-elision-needed"))

    def test_a_preserved_segment_head_ledger_attachment_is_never_dropped(self):
        """A ledger-type attachment that is the HEAD of a preservedSegment survives (D1a)."""
        rows, _ = boundary_rows(pre=3, post=3, pre_chars=100, post_chars=500)
        ledger = {
            "type": "attachment",
            "uuid": str(uuid.uuid4()),
            "parentUuid": rows[0]["uuid"],
            "attachment": {"type": "prompt_snapshot", "content": "L" * 5_000},
        }
        rows.insert(2, ledger)
        child = record(
            "user", "user",
            [{"type": "tool_result", "tool_use_id": "t", "content": "T" * 400}],
            ledger["uuid"],
        )
        rows.insert(3, child)
        boundary = boundary_of(rows)
        anchor = rows[rows.index(boundary) + 1]["uuid"]
        boundary["compactMetadata"] = {
            "preservedSegment": {
                "headUuid": ledger["uuid"],
                "tailUuid": child["uuid"],
                "anchorUuid": anchor,
            }
        }
        result, written = self.run_compact(rows, ceiling_tokens=50_000)
        report = result.report
        self.assertEqual(report["attachment_records_dropped"], 0)
        kept = [row for row in written if row.get("uuid") == ledger["uuid"]]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["attachment"]["content"], "L" * 5_000)
        self.assertEqual(report["loader_view_recheck"], "unchanged")
        self.assertIn(result.reason, (None, "no-elision-needed"))

    def test_preserved_records_keep_their_identity_when_their_content_folds(self):
        """Round 19 (supersedes the D1a never-stubbed rule): a preserved record's
        big block may fold to a pointer, but the record stays, once, with its
        uuid, parentUuid, type and tool_use_id byte-exact, and the loader view
        of the output is unchanged.  A live seat resumed cleanly this way."""
        rows, _ = boundary_rows(pre=6, post=3, pre_chars=100, post_chars=500)
        big = record(
            "user", "user",
            [{"type": "tool_result", "tool_use_id": "big", "content": "B" * 20_000}],
            rows[0]["uuid"],
        )
        rows.insert(2, big)
        boundary = boundary_of(rows)
        anchor = rows[rows.index(boundary) + 1]["uuid"]
        boundary["compactMetadata"] = {
            "preservedMessages": {"anchorUuid": anchor, "uuids": [big["uuid"]], "allUuids": []}
        }
        result, written = self.run_compact(rows, ceiling_tokens=30_000)
        report = result.report
        self.assertTrue(result.ok, result.reason)
        kept = [row for row in written if row.get("uuid") == big["uuid"]]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["parentUuid"], big["parentUuid"])
        self.assertEqual(kept[0]["type"], big["type"])
        block = kept[0]["message"]["content"][0]
        self.assertEqual(block["type"], "tool_result")
        self.assertEqual(block["tool_use_id"], "big")
        self.assertNotEqual(block["content"], "B" * 20_000)
        self.assertEqual(report["pointer_mismatch_count"], 0)
        self.assertEqual(report["loader_view_recheck"], "unchanged")

    # -- D1b: the output loader view is re-checked -----------------------------

    def test_the_output_loader_view_is_rechecked_and_unchanged_on_a_pass(self):
        rows, _ = boundary_rows(pre=4, post=4, pre_chars=100, post_chars=500)
        result, _ = self.run_compact(rows, ceiling_tokens=30_000)
        self.assertEqual(result.report["loader_view_recheck"], "unchanged")

    def test_a_changed_output_loader_view_refuses_with_loader_view_changed(self):
        """D1b refusal: if the written records resolve to a different boundary,
        the install is refused with reason loader-view-changed."""
        rows, _ = boundary_rows(pre=4, post=4, pre_chars=100, post_chars=500)
        real = oc.loader_visible_positions
        calls = {"n": 0}

        def tampered(records, chain, excluded=None):
            calls["n"] += 1
            view = real(records, chain, excluded)
            if calls["n"] == 2:  # the re-run on the OUTPUT records
                return oc.LoaderView(
                    view.chain,
                    view.dependencies,
                    view.protected,
                    boundary_uuid="00000000-0000-4000-8000-000000000000",
                )
            return view

        oc.loader_visible_positions = tampered
        try:
            result, written = self.run_compact(rows, ceiling_tokens=30_000)
        finally:
            oc.loader_visible_positions = real
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "loader-view-changed")
        self.assertEqual(
            result.report["loader_view_recheck"], "boundary-anchor-or-preserved-changed"
        )
        self.assertEqual(written, [])  # the output file was removed again

    def test_an_unresolvable_output_loader_view_refuses_with_loader_view_changed(self):
        """D1b refusal: a ChainError when re-running the view on the output."""
        rows, _ = boundary_rows(pre=4, post=4, pre_chars=100, post_chars=500)
        real = oc.loader_visible_positions
        calls = {"n": 0}

        def raising(records, chain, excluded=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise oc.ChainError("boom")
            return real(records, chain, excluded)

        oc.loader_visible_positions = raising
        try:
            result, _ = self.run_compact(rows, ceiling_tokens=30_000)
        finally:
            oc.loader_visible_positions = real
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "loader-view-changed")
        self.assertEqual(result.report["loader_view_recheck"], "loader-view-unresolvable-after-write")
        self.assertIn("boom", result.report["loader_view_error_after"])

    # -- D1 nit: a boundary on a sidechain record is ignored, not fatal --------

    def test_a_boundary_on_a_sidechain_record_is_ignored_not_fatal(self):
        rows = chain_rows(length=8)  # 9 records: summary + 8 turns
        main_tip = rows[-1]
        side_root = record(
            "user", "user", [{"type": "text", "text": "side root"}], rows[0]["uuid"],
            isSidechain=True,
        )
        side_boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": str(uuid.uuid4()),
            "parentUuid": side_root["uuid"],
            "isSidechain": True,
        }
        rows.append(side_root)
        rows.append(side_boundary)
        tip = record(
            "assistant", "assistant", [{"type": "text", "text": "main tip"}], main_tip["uuid"]
        )
        rows.append(tip)
        result, _ = self.run_compact(rows, ceiling_tokens=30_000)
        report = result.report
        # the sidechain boundary is ignored (the old code failed the whole pass
        # with loader-view-error); the whole foreground chain is visible
        self.assertNotEqual(result.reason, "loader-view-error")
        self.assertEqual(report["loader_visible_records"], 10)
        self.assertEqual(report["loader_view_recheck"], "unchanged")

    def test_a_foreground_boundary_still_wins_over_a_newer_sidechain_one(self):
        rows, _ = boundary_rows(pre=4, post=4, pre_chars=100, post_chars=500)
        main_tip = rows[-1]
        side_root = record(
            "user", "user", [{"type": "text", "text": "side"}], rows[0]["uuid"],
            isSidechain=True,
        )
        side_boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": str(uuid.uuid4()),
            "parentUuid": side_root["uuid"],
            "isSidechain": True,
        }
        rows.append(side_root)
        rows.append(side_boundary)
        # a newer MAIN-chain tip after the side branch, so the walk starts on
        # the foreground chain and the sidechain boundary is not on it
        rows.append(record(
            "assistant", "assistant", [{"type": "text", "text": "main tip"}], main_tip["uuid"]
        ))
        result, _ = self.run_compact(rows, ceiling_tokens=30_000)
        report = result.report
        self.assertNotEqual(result.reason, "loader-view-error")
        # the FOREGROUND boundary was used: boundary + 4 post-boundary + the tip
        self.assertEqual(report["loader_visible_records"], 6)


    # -- round 8: the converging fold -----------------------------------------

    def range_fold_rows(self, old=120, tail=6, block_chars=120, human_chars=90):
        """Built like the measured 29 Nov failure: many SHORT tool blocks
        (below stub_over_chars, so the per-block pass cannot elide them) plus
        human prose, so the ceiling is reachable only through range folds."""
        rows = []
        parent = None
        for index in range(old + tail):
            role = "user" if index % 2 == 0 else "assistant"
            if index < old:
                blocks = [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t%d" % index,
                        "content": "out %d " % index + "x" * block_chars,
                    }
                ]
                if role == "user":
                    blocks.append(
                        {"type": "text", "text": "operator words %d: " % index + "y" * human_chars}
                    )
            else:
                blocks = [{"type": "text", "text": "closing note %d " % index + "z" * 400}]
            rows.append(record(role, role, blocks, parent))
            parent = rows[-1]["uuid"]
        return rows

    def test_range_fold_converges_and_every_block_reads_back_byte_exact(self):
        rows = self.range_fold_rows()
        # every old block is below stub_over_chars, so the per-block pass elides
        # nothing: only the converging fold can reach the ceiling
        result, written = self.run_compact(
            rows,
            # round 10 (F1): folded members keep non-empty placeholders, which
            # the budget loop measures, so the ceiling must leave room for them
            ceiling_tokens=50_000,
            harness={"harness_tokens": 200},
            keep_recent_records=6,
            stub_over_chars=300,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(report["ceiling_met"])
        self.assertGreater(report["range_folds"], 0)
        self.assertGreater(report["convergence_steps"], 0)
        self.assertEqual(report["tail_records_final"], 6)
        self.assertEqual(report["loader_view_recheck"], "unchanged")
        self.assertEqual(report["pointer_mismatch_count"], 0)
        self.assertEqual(report["group_mismatch_count"], 0)
        self.assertEqual(report["human_relocation_missing"], [])
        self.assertEqual(report["human_relocation_mismatch"], [])
        self.assertGreater(report["human_blocks_relocated"], 0)
        self.assertEqual(
            set(report["human_words_changed_keys"]), set(report["human_blocks_relocated_keys"])
        )
        # one stub record per range, carrying the range pointer
        stubs = [row for row in written if "[folded" in json.dumps(row.get("message"))]
        self.assertEqual(len(stubs), report["range_folds"])
        # every folded block reads back byte-exact from the index
        index = oc.ElisionIndex(Path(report["index_path"]))
        try:
            covered = set()
            for span in report["ranges"]:
                self.assertIn("first_line", span)
                self.assertIn("last_line", span)
                self.assertIn("blocks", span)
                self.assertIn("human_messages", span)
                covered.update(range(span["first_line"] - 1, span["last_line"]))
            self.assertTrue(covered)
            tail_start = len(rows) - 6
            for position in sorted(covered):
                self.assertLess(position, tail_start, "the recent tail is never folded")
                content = rows[position]["message"]["content"]
                if isinstance(content, str):
                    keys = [("r%d-s" % position, content)]
                else:
                    keys = [
                        (
                            "r%d-%d" % (position, block_index),
                            # round 10 (F3): text blocks archive their text,
                            # every non-text block archives its whole sorted json
                            part["text"]
                            if isinstance(part, dict)
                            and part.get("type") == "text"
                            and isinstance(part.get("text"), str)
                            else json.dumps(part, ensure_ascii=False, sort_keys=True),
                        )
                        for block_index, part in enumerate(content)
                    ]
                for key, original in keys:
                    self.assertEqual(index.body(key), original, key)
        finally:
            index.close()

    def test_protected_records_are_never_inside_a_range(self):
        rows, boundary_position = boundary_rows(pre=4, post=30, pre_chars=100, post_chars=120)
        boundary = boundary_of(rows)
        anchor = rows[boundary_position + 1]["uuid"]
        preserved = [rows[1]["uuid"], rows[3]["uuid"]]
        boundary["compactMetadata"] = {
            "preservedMessages": {"anchorUuid": anchor, "uuids": preserved, "allUuids": []}
        }
        result, written = self.run_compact(
            rows,
            ceiling_tokens=500,
            harness={"harness_tokens": 100},
            keep_recent_records=4,
            stub_over_chars=300,
            fold_prose=True,
        )
        report = result.report
        self.assertGreater(report["range_folds"], 0)
        self.assertEqual(report["loader_view_recheck"], "unchanged")
        protected_lines = {
            index + 1 for index, row in enumerate(rows) if row["uuid"] in set(preserved) | {anchor}
        }
        for span in report["ranges"]:
            span_lines = set(range(span["first_line"], span["last_line"] + 1))
            self.assertFalse(span_lines & protected_lines, span)
        # the preserved records keep their text verbatim, not a range stub
        by_uuid = {row["uuid"]: row for row in written}
        for uid in preserved:
            self.assertIn("p" * 100, json.dumps(by_uuid[uid]))
            self.assertNotIn("[folded", json.dumps(by_uuid[uid]))

    def test_tail_shrink_reaches_floor_and_installs_anyway_with_ceiling_reason(self):
        """The recent tail alone is bigger than the whole conversation budget:
        even folding every older stretch and shrinking the tail to the floor
        cannot meet the ceiling, so the smallest result installs anyway and the
        report marks ceiling_met False with reason tail-exceeds-ceiling."""
        rows = self.range_fold_rows(old=40, tail=10, block_chars=100, human_chars=80)
        for index in range(40, 50):
            rows[index]["message"]["content"] = [
                {"type": "text", "text": "huge tail %d " % index + "t" * 5000}
            ]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=50_000,
            harness={"harness_tokens": 100},
            keep_recent_records=10,
            stub_over_chars=300,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertFalse(report["ceiling_met"])
        self.assertEqual(report["ceiling_reason"], "tail-exceeds-ceiling")
        self.assertEqual(report["tail_records_final"], oc.RANGE_TAIL_FLOOR)
        self.assertGreaterEqual(report["tail_records_final"], 4)
        self.assertGreater(report["range_folds"], 0)
        self.assertIsNotNone(result.out_path)
        self.assertTrue(result.out_path.exists())

    def test_ceiling_not_met_still_refuses_when_nothing_can_be_folded(self):
        """Round 8 keeps the old refusal: with prose folding off and every
        record carrying prose, no range may fold, so the folded result is not
        smaller than the source and the pass refuses with ceiling-not-met."""
        rows = []
        parent = None
        for index in range(12):
            rows.append(
                record(
                    "user", "user",
                    [{"type": "text", "text": "note %d " % index + "y" * 40_000}],
                    parent,
                )
            )
            parent = rows[-1]["uuid"]
        result, _ = self.run_compact(
            rows,
            ceiling_tokens=70_000,
            harness={"harness_tokens": 0},
            keep_recent_records=0,
            stub_over_chars=400,
            fold_prose=False,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "ceiling-not-met")
        self.assertEqual(result.report["range_folds"], 0)
        self.assertIsNone(result.out_path)

    # -- round 10: Bunta's HOLD on rounds 7+8 (F1-F4) ------------------------

    def test_folded_members_keep_non_empty_placeholders(self):
        """F1 (measured on a real resumed session): a folded member emptied to
        "" or [] makes `claude --resume` fail its first turn with API 400
        "user messages must have non-empty content".  Every folded member
        keeps a minimal non-empty placeholder; no empty text block remains."""
        rows = self.range_fold_rows()
        result, written = self.run_compact(
            rows,
            ceiling_tokens=1000,
            harness={"harness_tokens": 200},
            keep_recent_records=6,
            stub_over_chars=300,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["range_folds"], 0)
        folded_positions = set()
        for span in report["ranges"]:
            folded_positions.update(range(span["first_line"] - 1, span["last_line"]))
        heads = len(report["ranges"])
        self.assertTrue(folded_positions)
        placeholders = 0
        for row in written:
            message = row.get("message")
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            self.assertNotEqual(content, "", "an emptied string member breaks resume")
            self.assertNotEqual(content, [], "an emptied list member breaks resume")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        self.assertTrue(part.get("text"), "an empty text block breaks resume")
            if "[in range g" in json.dumps(message):
                placeholders += 1
        # every folded member is either the head stub or a range placeholder
        # (a head whose list carried several blocks keeps placeholders in the
        # non-stub parts too, so it may count on both sides)
        self.assertGreaterEqual(placeholders, len(folded_positions) - heads)
        for position in folded_positions:
            body = json.dumps(written[position]["message"])
            self.assertTrue("[folded" in body or "[in range g" in body, position)

    def test_non_text_blocks_archive_whole_sorted_json(self):
        """F3: a tool_use, a tool_result and a thinking block folded by a range
        archive their WHOLE block (sorted json.dumps) in the index, so each
        index body equals the SOURCE line's block, not block_text's excerpt."""
        rows = []
        parent = None
        for index in range(39):
            if index % 3 == 0:
                role = "assistant"
                content = [
                    {"type": "thinking", "thinking": "ponder %d " % index + "h" * 200, "signature": "sig%d" % index},
                    {"type": "tool_use", "id": "toolu_%d" % index, "name": "Bash", "input": {"command": "ls %d" % index, "description": "d" * 200}},
                ]
            elif index % 3 == 1:
                role = "user"
                content = [
                    {"type": "tool_result", "tool_use_id": "toolu_%d" % (index - 1), "content": "out %d " % index + "o" * 200, "is_error": False},
                ]
            else:
                role = "user" if index % 2 == 0 else "assistant"
                content = [{"type": "text", "text": "note %d " % index + "n" * 200}]
            rows.append(record(role, role, content, parent))
            parent = rows[-1]["uuid"]
        for index in range(6):
            rows.append(record("user", "user", [{"type": "text", "text": "closing %d " % index + "z" * 400}], parent))
            parent = rows[-1]["uuid"]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=800,
            harness={"harness_tokens": 100},
            keep_recent_records=6,
            stub_over_chars=10_000,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["range_folds"], 0)
        index = oc.ElisionIndex(Path(report["index_path"]))
        try:
            covered = set()
            for span in report["ranges"]:
                covered.update(range(span["first_line"] - 1, span["last_line"]))
            self.assertTrue(covered)
            checked = 0
            for position in sorted(covered):
                if position >= len(rows) - 6:
                    continue  # the recent tail is never folded
                content = rows[position]["message"]["content"]
                for block_index, part in enumerate(content):
                    key = "r%d-%d" % (position, block_index)
                    body = index.body(key)
                    self.assertIsNotNone(body, key)
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        self.assertEqual(body, part["text"], key)
                    else:
                        # compared with the SOURCE line's block, whole
                        self.assertEqual(body, json.dumps(part, ensure_ascii=False, sort_keys=True), key)
                        checked += 1
            # tool_use, tool_result and thinking blocks were all folded and archived whole
            self.assertGreaterEqual(checked, 3)
        finally:
            index.close()

    def test_big_per_block_cut_without_range_fold_installs_over_ceiling(self):
        """F2: with fold_prose=0 no range fold runs, but a large per-block cut
        (tool output over stub_over_chars) that still leaves the reload over
        the ceiling INSTALLS anyway -- R-0069: a large cut never refuses; the
        caller alarms over-ceiling."""
        rows = []
        parent = None
        for index in range(20):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "tool_result", "tool_use_id": "t%d" % index, "content": "out %d " % index + "x" * 2000}], parent))
            parent = rows[-1]["uuid"]
        for index in range(4):
            rows.append(record("user", "user", [{"type": "text", "text": "huge tail %d " % index + "t" * 9000}], parent))
            parent = rows[-1]["uuid"]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=50_000,
            harness={"harness_tokens": 100},
            keep_recent_records=4,
            stub_over_chars=300,
            fold_prose=False,
        )
        report = result.report
        self.assertEqual(report["range_folds"], 0)
        self.assertFalse(report["fold_prose"])
        self.assertGreater(report["elided_blocks"], 0)
        self.assertLess(report["text_chars_after"], report["text_chars_before"])
        self.assertFalse(report["ceiling_met"])
        self.assertEqual(report["ceiling_reason"], "tail-exceeds-ceiling")
        self.assertTrue(result.ok, result.reason)
        self.assertIsNotNone(result.out_path)
        self.assertTrue(result.out_path.exists())

    def test_run_boundary_never_splits_a_tool_use_tool_result_pair(self):
        """F4: a run boundary never splits a tool_use from its tool_result.
        Here the tool_result sits in the untouchable recent tail, so the
        tool_use record just before it must not fold either."""
        rows = []
        parent = None
        for index in range(30):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "tool_result", "tool_use_id": "t%d" % index, "content": "out %d " % index + "x" * 200}], parent))
            parent = rows[-1]["uuid"]
        rows.append(record("assistant", "assistant", [{"type": "tool_use", "id": "toolu_tail", "name": "Bash", "input": {"command": "make all", "description": "d" * 300}}], parent))
        use_position = len(rows) - 1
        parent = rows[-1]["uuid"]
        rows.append(record("user", "user", [{"type": "tool_result", "tool_use_id": "toolu_tail", "content": "build ok " + "b" * 200}], parent))
        result_position = len(rows) - 1
        parent = rows[-1]["uuid"]
        rows.append(record("user", "user", [{"type": "text", "text": "closing note " + "z" * 400}], parent))
        result, written = self.run_compact(
            rows,
            ceiling_tokens=600,
            harness={"harness_tokens": 100},
            keep_recent_records=2,
            stub_over_chars=10_000,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["range_folds"], 0)
        covered = set()
        for span in report["ranges"]:
            covered.update(range(span["first_line"] - 1, span["last_line"]))
        self.assertNotIn(use_position, covered)
        self.assertNotIn(result_position, covered)
        # both halves keep their original content verbatim
        self.assertEqual(written[use_position]["message"]["content"][0]["input"], {"command": "make all", "description": "d" * 300})
        self.assertIn("build ok", written[result_position]["message"]["content"][0]["content"])

    def test_pair_straddling_a_range_edge_moves_the_edge(self):
        """Round 11 (R-0069): when a non-foldable record (an attachment-bearing
        one) sits between a tool_use and its tool_result, the pair lands in two
        different runs -- the EDGE MOVES: the runs merge and BOTH halves fold
        into the SAME range.  The attachment record between them stays out of
        the range (never archived, never placeholdered): it keeps its payload
        verbatim.  The tool_use keeps its id and name with input {}, the
        tool_result keeps its tool_use_id with content "[in range gNN]"."""
        rows = []
        parent = None
        for index in range(12):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "tool_result", "tool_use_id": "t%d" % index, "content": "out %d " % index + "x" * 200}], parent))
            parent = rows[-1]["uuid"]
        rows.append(record("assistant", "assistant", [{"type": "tool_use", "id": "toolu_split", "name": "Bash", "input": {"command": "make", "description": "d" * 300}}], parent))
        use_position = len(rows) - 1
        parent = rows[-1]["uuid"]
        attachment = {"type": "attachment", "uuid": str(uuid.uuid4()), "parentUuid": parent, "attachment": {"type": "file", "content": "a" * 500}}
        attachment_position = len(rows)
        rows.append(attachment)
        parent = attachment["uuid"]
        rows.append(record("user", "user", [{"type": "tool_result", "tool_use_id": "toolu_split", "content": "done " + "b" * 200}], parent))
        result_position = len(rows) - 1
        parent = rows[-1]["uuid"]
        for index in range(4):
            rows.append(record("user", "user", [{"type": "text", "text": "closing %d " % index + "z" * 400}], parent))
            parent = rows[-1]["uuid"]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=400,
            harness={"harness_tokens": 50},
            keep_recent_records=2,
            stub_over_chars=10_000,
            fold_prose=True,
            # This test pins RANGE behaviour around an attachment; round 19's
            # attachment-content fold is tested on its own.
            fold_attachment_content=False,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["range_folds"], 0)
        spans = [span for span in report["ranges"]]
        pair_spans = [
            span for span in spans
            if span["first_line"] - 1 <= use_position < span["last_line"]
            and span["first_line"] - 1 <= result_position < span["last_line"]
        ]
        # both halves folded into ONE range: the edge moved, the pair is whole
        self.assertEqual(len(pair_spans), 1)
        placeholder = "[in range {}]".format(pair_spans[0]["gid"])
        # the tool_use keeps its id and name, input {} (R-0069 placeholder)
        use_block = written[use_position]["message"]["content"][0]
        self.assertEqual(use_block["type"], "tool_use")
        self.assertEqual(use_block["id"], "toolu_split")
        self.assertEqual(use_block["name"], "Bash")
        self.assertEqual(use_block["input"], {})
        # the tool_result keeps its tool_use_id, content "[in range gNN]"
        result_block = written[result_position]["message"]["content"][0]
        self.assertEqual(result_block["type"], "tool_result")
        self.assertEqual(result_block["tool_use_id"], "toolu_split")
        self.assertEqual(result_block["content"], placeholder)
        # the attachment record between the halves is NOT folded: it stays
        # byte-identical to the source record (never archived, never a
        # placeholder) even though the range span steps over its line
        self.assertEqual(
            json.dumps(written[attachment_position], sort_keys=True),
            json.dumps(attachment, sort_keys=True),
        )
        self.assertEqual(written[attachment_position]["attachment"], {"type": "file", "content": "a" * 500})

    def test_round_19_old_hook_context_folds_byte_exact_and_the_tail_keeps_its_own(self):
        """Round 19: an old hook_additional_context (a voice transcript) folds to
        pointers -- same record, same uuid, same keys and value types -- with
        the whole payload byte-exact in the index; one inside the recent tail
        stays verbatim."""
        rows = []
        parent = None
        old_payload = {"type": "hook_additional_context",
                       "content": ["[voice transcript] " + "spoken words " * 80]}
        old = {"type": "attachment", "uuid": str(uuid.uuid4()), "parentUuid": parent,
               "attachment": json.loads(json.dumps(old_payload))}
        rows.append(old)
        parent = old["uuid"]
        for index in range(10):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "text", "text": "turn %d " % index + "w" * 300}], parent))
            parent = rows[-1]["uuid"]
        tail_payload = {"type": "hook_additional_context",
                        "content": ["[voice transcript] " + "recent words " * 80]}
        recent = {"type": "attachment", "uuid": str(uuid.uuid4()), "parentUuid": parent,
                  "attachment": json.loads(json.dumps(tail_payload))}
        rows.append(recent)
        parent = recent["uuid"]
        rows.append(record("user", "user", [{"type": "text", "text": "last"}], parent))
        result, written = self.run_compact(rows, keep_recent_records=3, fold_attachment_content=True)
        self.assertTrue(result.ok, result.reason)
        report = result.report
        self.assertEqual(report["attachments_folded"], 1)
        self.assertEqual(report["attachment_index_missing"], [])
        folded = [row for row in written if row.get("uuid") == old["uuid"]]
        self.assertEqual(len(folded), 1)
        payload = folded[0]["attachment"]
        self.assertEqual(sorted(payload), sorted(old_payload))
        self.assertIsInstance(payload["content"], list)
        self.assertIn("byte-exact in the index as r0-att", payload["content"][0])
        index = oc.ElisionIndex(Path(report["index_path"]))
        self.addCleanup(index.close)
        self.assertEqual(index.body("r0-att"), json.dumps(old_payload))
        kept = [row for row in written if row.get("uuid") == recent["uuid"]]
        self.assertEqual(kept[0]["attachment"], tail_payload)

    def _round_20_attachment_pass(self, payload):
        """A native-shaped old attachment plus foldable prose, on a copy only."""
        rows = [{"type": "attachment", "uuid": str(uuid.uuid4()),
                 "parentUuid": None, "attachment": json.loads(json.dumps(payload))}]
        for index in range(10):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "text", "text": "turn " + "w" * 600}], rows[-1]["uuid"]))
        result, written = self.run_compact(
            rows, keep_recent_records=2, fold_prose=True, fold_attachment_content=True,
        )
        self.assertTrue(result.ok or result.reason == "no-elision-needed", result.reason)
        actual = next(row["attachment"] for row in written if row.get("uuid") == rows[0]["uuid"])
        return result, actual

    def test_round_20_native_image_and_pdf_attachments_keep_encoded_bytes(self):
        """Native file content has type image/pdf and file.base64, not prose."""
        import base64
        import struct
        import zlib
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
        pixels = b"".join(b"\0" + bytes((x * 37 + y * 17) % 256 for x in range(48)) for y in range(16))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
        pdf = b"%PDF-1.4\n%" + b"native-shape regression " * 40 + b"\n%%EOF\n"
        for kind, data in (("image", png), ("pdf", pdf)):
            with self.subTest(kind=kind):
                encoded = base64.b64encode(data).decode("ascii")
                self.assertGreater(len(encoded), oc.ATTACHMENT_FOLD_MIN_CHARS)
                payload = {"type": "file", "filename": "/tmp/" + "path/" * 60 + "attachment",
                           "displayPath": "display/" * 40,
                           "content": {"type": kind, "file": {"base64": encoded,
                               "type": "image/png" if kind == "image" else "application/pdf",
                               "originalSize": len(data)}}}
                result, actual = self._round_20_attachment_pass(payload)
                self.assertEqual(actual, payload)
                self.assertEqual(base64.b64decode(actual["content"]["file"]["base64"], validate=True), data)
                self.assertEqual(result.report["attachments_folded"], 0)

    def test_round_20_text_file_folds_only_documented_text(self):
        payload = {"type": "file", "filename": "/tmp/" + "long/" * 60 + "notes.txt",
                   "content": {"type": "text", "file": {"filePath": "/tmp/" + "long/" * 60 + "notes.txt",
                       "content": "plain file words " * 100, "numLines": 100,
                       "base64": "encoded-metadata" * 50}}, "identity": "id" * 150}
        result, actual = self._round_20_attachment_pass(payload)
        self.assertIn("byte-exact in the index", actual["content"]["file"]["content"])
        restored = json.loads(json.dumps(actual))
        restored["content"]["file"]["content"] = payload["content"]["file"]["content"]
        self.assertEqual(restored, payload)
        self.assertEqual(result.report["attachment_index_missing"], [])
        index = oc.ElisionIndex(Path(result.report["index_path"]))
        self.addCleanup(index.close)
        self.assertEqual(index.body("r0-att"), json.dumps(payload))

    def test_round_20_notebook_folds_source_and_output_text_only(self):
        payload = {"type": "file", "filename": "notebook.ipynb", "content": {"type": "notebook", "file": {
            "filePath": "/tmp/" + "long/" * 60 + "notebook.ipynb", "cells": [{
                "source": "source words " * 100, "cell_type": "code", "id": "cell-id" * 50,
                "outputs": [{"text": ["output words " * 100], "data": {"image/png": "encoded" * 100},
                             "output_type": "display_data"}]}]}}}
        result, actual = self._round_20_attachment_pass(payload)
        cell = actual["content"]["file"]["cells"][0]
        self.assertIn("byte-exact in the index", cell["source"])
        self.assertIn("byte-exact in the index", cell["outputs"][0]["text"][0])
        cell["source"] = payload["content"]["file"]["cells"][0]["source"]
        cell["outputs"][0]["text"] = payload["content"]["file"]["cells"][0]["outputs"][0]["text"]
        self.assertEqual(actual, payload)
        self.assertEqual(result.report["attachments_folded"], 1)

    def test_round_20_hook_metadata_and_unknown_shapes_stay_exact(self):
        stub = "[folded known prose]"
        payload = {"type": "hook_additional_context", "content": ["voice words " * 100],
                   "hookName": "hook-name" * 50, "toolUseID": "identity" * 50}
        actual = oc.fold_attachment_payload(payload, stub)
        self.assertEqual(actual, {**payload, "content": [stub]})
        for unknown in (
            {"type": "file", "content": {"type": "new-format", "text": "keep" * 200}},
            {"type": "hook_additional_context", "content": {"data": "keep" * 200}},
            {"type": "future-attachment", "content": "keep" * 200},
        ):
            self.assertEqual(oc.fold_attachment_payload(unknown, stub), unknown)

    def test_pair_straddling_a_text_bearing_boundary_drops_instead(self):
        """Round 11 (R-0069) with F4: a text-bearing compact_boundary between
        the halves is a HARD barrier -- the edge never moves across it, so
        NEITHER half folds (the boundary keeps resume semantics verbatim)."""
        rows = []
        parent = None
        for index in range(8):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "tool_result", "tool_use_id": "t%d" % index, "content": "out %d " % index + "x" * 200}], parent))
            parent = rows[-1]["uuid"]
        rows.append(record("assistant", "assistant", [{"type": "tool_use", "id": "toolu_barrier", "name": "Bash", "input": {"command": "make", "description": "d" * 300}}], parent))
        use_position = len(rows) - 1
        parent = rows[-1]["uuid"]
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": str(uuid.uuid4()),
            "parentUuid": parent,
            "message": {"role": "system", "content": [{"type": "text", "text": "boundary note " + "b" * 300}]},
        }
        rows.append(boundary)
        boundary_position = len(rows) - 1
        parent = boundary["uuid"]
        rows.append(record("user", "user", [{"type": "tool_result", "tool_use_id": "toolu_barrier", "content": "done " + "b" * 200}], parent))
        result_position = len(rows) - 1
        parent = rows[-1]["uuid"]
        for index in range(4):
            rows.append(record("user", "user", [{"type": "text", "text": "closing %d " % index + "z" * 400}], parent))
            parent = rows[-1]["uuid"]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=400,
            harness={"harness_tokens": 50},
            keep_recent_records=2,
            stub_over_chars=10_000,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        covered = set()
        for span in report["ranges"]:
            covered.update(range(span["first_line"] - 1, span["last_line"]))
        self.assertNotIn(use_position, covered)
        self.assertNotIn(result_position, covered)
        self.assertNotIn(boundary_position, covered)
        self.assertEqual(written[use_position]["message"]["content"][0]["input"], {"command": "make", "description": "d" * 300})
        self.assertIn("done", written[result_position]["message"]["content"][0]["content"])
        self.assertIn("boundary note", json.dumps(written[boundary_position]))

    def test_dropped_record_cascades_the_drop_to_its_other_pair(self):
        """Round 12 (Bunta T2): the tool-pair drop CASCADES.  Record 4 is
        dropped because pair A's tool_result sits in the untouchable tail;
        record 4 also holds pair B's tool_result, whose tool_use sits in
        record 1 of the SAME run -- so pair B drops too.  No pair is ever
        split (one half folded to a placeholder against a verbatim other
        half)."""
        rows = []
        parent = None
        rows.append(record("user", "user", [{"type": "text", "text": "note 0 " + "a" * 200}], parent))
        parent = rows[-1]["uuid"]
        rows.append(record("assistant", "assistant", [{"type": "tool_use", "id": "toolu_B", "name": "Bash", "input": {"command": "b", "description": "d" * 200}}], parent))
        b_use = len(rows) - 1
        parent = rows[-1]["uuid"]
        rows.append(record("user", "user", [{"type": "text", "text": "note 2 " + "c" * 200}], parent))
        parent = rows[-1]["uuid"]
        rows.append(record("user", "user", [{"type": "text", "text": "note 3 " + "e" * 200}], parent))
        parent = rows[-1]["uuid"]
        # record 4 holds pair B's tool_result AND pair A's tool_use
        rows.append(record("user", "user", [
            {"type": "tool_result", "tool_use_id": "toolu_B", "content": "out B " + "f" * 200},
            {"type": "tool_use", "id": "toolu_A", "name": "Bash", "input": {"command": "a", "description": "g" * 200}},
        ], parent))
        dropped_record = len(rows) - 1
        parent = rows[-1]["uuid"]
        # pair A's tool_result is in the untouchable tail (in no run)
        rows.append(record("user", "user", [{"type": "tool_result", "tool_use_id": "toolu_A", "content": "out A " + "h" * 200}], parent))
        tail_result = len(rows) - 1
        merged = oc.runs_keep_tool_pairs_whole(rows, [[0, 1, 2, 3, 4]])
        folded = [position for run in merged for position in run]
        # pair A: the in-run half drops because its result is in the tail
        self.assertNotIn(dropped_record, folded)
        self.assertNotIn(tail_result, folded)
        # the cascade: pair B's tool_use drops too, so pair B is not split
        self.assertNotIn(b_use, folded)
        # the untouched records still fold
        self.assertEqual(folded, [0, 2, 3])

    def test_folded_thinking_block_keeps_its_signature_with_placeholder_text(self):
        """Round 12 (Bunta T1): a folded thinking block KEEPS its signature
        with the placeholder as the new thinking text -- the shape round 10's
        live resume probe proved the API accepts (one claude -p resume turn
        answered RESUME-OK with no API error), re-proven by round 12's probe."""
        rows = []
        parent = None
        for index in range(12):
            role = "assistant" if index % 2 else "user"
            content = [
                {"type": "thinking", "thinking": "ponder %d " % index + "h" * 300, "signature": "sig%d" % index},
                {"type": "text", "text": "note %d " % index + "a" * 300},
            ]
            rows.append(record(role, role, content, parent))
            parent = rows[-1]["uuid"]
        for index in range(4):
            rows.append(record("user", "user", [{"type": "text", "text": "closing %d " % index + "z" * 400}], parent))
            parent = rows[-1]["uuid"]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=300,
            harness={"harness_tokens": 50},
            keep_recent_records=4,
            stub_over_chars=10_000,
            fold_prose=True,
        )
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(result.report["range_folds"], 0)
        covered = set()
        for span in result.report["ranges"]:
            covered.update(range(span["first_line"] - 1, span["last_line"]))
        self.assertTrue(covered)
        folded_thinking = []
        for position in sorted(covered):
            if position >= len(rows) - 4:
                continue  # the recent tail is never folded
            content = written[position].get("message", {}).get("content")
            source_content = rows[position]["message"]["content"]
            if not isinstance(content, list):
                continue
            for part, source in zip(content, source_content):
                if (
                    isinstance(part, dict)
                    and part.get("type") == "thinking"
                    and part.get("thinking") != source.get("thinking")
                ):
                    folded_thinking.append((part, source))
        self.assertTrue(folded_thinking)
        for part, source in folded_thinking:
            # the signature is KEPT, the thinking text is the placeholder
            self.assertEqual(part["signature"], source["signature"])
            self.assertTrue(part["thinking"])  # non-empty placeholder (F1)
            self.assertTrue(
                part["thinking"].startswith("[in range") or part["thinking"].startswith("[folded"),
                part["thinking"],
            )

    def test_text_bearing_boundary_and_carried_summary_are_never_folded(self):
        """F4: a compact_boundary or an isCompactSummary record that carries
        text, in the middle of the old history, is never folded -- not even
        stepped over inside a folded span."""
        rows = []
        parent = None
        for index in range(6):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "tool_result", "tool_use_id": "pre%d" % index, "content": "pre %d " % index + "p" * 100}], parent))
            parent = rows[-1]["uuid"]
        boundary = {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": str(uuid.uuid4()),
            "parentUuid": parent,
            "message": {"role": "system", "content": [{"type": "text", "text": "boundary note " + "b" * 300}]},
        }
        rows.append(boundary)
        boundary_position = len(rows) - 1
        parent = boundary["uuid"]
        summary = record("user", "user", [{"type": "text", "text": "carried summary words " + "s" * 400}], parent, isCompactSummary=True)
        rows.append(summary)
        summary_position = len(rows) - 1
        parent = summary["uuid"]
        for index in range(40):
            role = "user" if index % 2 == 0 else "assistant"
            rows.append(record(role, role, [{"type": "tool_result", "tool_use_id": "post%d" % index, "content": "post %d " % index + "q" * 200}], parent))
            parent = rows[-1]["uuid"]
        result, written = self.run_compact(
            rows,
            ceiling_tokens=500,
            harness={"harness_tokens": 100},
            keep_recent_records=4,
            stub_over_chars=10_000,
            fold_prose=True,
        )
        report = result.report
        self.assertTrue(result.ok, result.reason)
        self.assertGreater(report["range_folds"], 0)
        covered = set()
        for span in report["ranges"]:
            covered.update(range(span["first_line"] - 1, span["last_line"]))
        self.assertNotIn(boundary_position, covered)
        self.assertNotIn(summary_position, covered)
        by_uuid = {row["uuid"]: row for row in written}
        self.assertIn("boundary note", json.dumps(by_uuid[boundary["uuid"]]))
        self.assertIn("carried summary words", json.dumps(by_uuid[summary["uuid"]]))


class FleetAcceptanceRegressionTests(unittest.TestCase):
    def test_latest_of_two_native_boundaries_wins(self):
        rows, first = boundary_rows(pre=2, post=2)
        second = {"type": "system", "subtype": "compact_boundary",
                  "uuid": str(uuid.uuid4()), "parentUuid": rows[-1]["uuid"],
                  "compactMetadata": {}}
        tail = record("user", "user", "LATEST OPERATOR INTENT", second["uuid"])
        rows += [second, tail]
        view = oc.loader_visible_positions(rows, oc.parent_chain(rows))
        self.assertEqual(view.boundary_uuid, second["uuid"])
        self.assertEqual(view.positions, frozenset({len(rows)-2, len(rows)-1}))

    def test_source_compare_and_swap_rejects_growth_epoch_and_pending_input(self):
        import hashlib
        import types
        path = Path(__file__).resolve().parents[5] / "all/.local/lib/dotcortex/compaction_settings.py"
        spec = importlib.util.spec_from_file_location("cas_settings", path)
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source.jsonl"; src.write_bytes(b"original")
            epoch = ("session", 10, 2, 100)
            owner = types.SimpleNamespace(session_id="session", pid=10,
                timer_generation=2, _idle_anchor=lambda:100, status="idle",
                _pty_still_owned=lambda:True,
                screen_classifier=types.SimpleNamespace(prompt_input_state=lambda:"empty"))
            digest = hashlib.sha256(src.read_bytes()).digest()
            self.assertTrue(mod.source_still_current(owner, src, digest, epoch))
            src.write_bytes(b"original plus new operator input")
            self.assertFalse(mod.source_still_current(owner, src, digest, epoch))
            src.write_bytes(b"original"); owner.timer_generation=3
            self.assertFalse(mod.source_still_current(owner, src, digest, epoch))
            owner.timer_generation=2
            owner.selector=types.SimpleNamespace(select=lambda timeout:["pending input"])
            self.assertFalse(mod.source_still_current(owner, src, digest, epoch))


class RealContextCalibrationTests(unittest.TestCase):
    """R-0069 (round 15): judge the ceiling against the REAL context.

    Bunta's audit: chars/4 over message text ran 2.3-2.5x low against measured
    seats, so a seat the engine called 39k could really be about 95k -- over the
    70k ceiling -- and round 13 would answer "not-needed" forever.
    """

    BODY = 14_000
    HUMAN = 16_000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.runs = 0

    def loaded_rows(self, usage=None, records=10):
        rows = []
        parent = None
        for index in range(records):
            role = "user" if index % 2 == 0 else "assistant"
            content = [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_%d" % index,
                    "content": "output %d\n" % index + "x" * self.BODY,
                }
            ]
            rows.append(record(role, role, content, parent, sessionId="123e4567-e89b-42d3-a456-426614174000"))
            parent = rows[-1]["uuid"]
        rows.append(
            record(
                "user", "user",
                [{"type": "text", "text": "operator " + "y" * self.HUMAN}],
                parent, sessionId="123e4567-e89b-42d3-a456-426614174000",
            )
        )
        parent = rows[-1]["uuid"]
        last = record(
            "assistant", "assistant", [{"type": "text", "text": "done"}],
            parent, sessionId="123e4567-e89b-42d3-a456-426614174000",
        )
        if usage is not None:
            last["message"]["usage"] = usage
        rows.append(last)
        return rows

    def compact(self, rows, ceiling_tokens=70_000, harness_tokens=0):
        self.runs += 1
        source = self.dir / "src{}.jsonl".format(self.runs)
        source.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        out = self.dir / "out{}.jsonl".format(self.runs)
        archive = self.dir / "arch{}".format(self.runs)
        result = oc.compact(
            source, out, archive,
            ceiling_tokens=ceiling_tokens,
            harness={"harness_tokens": harness_tokens},
            keep_recent_records=1,
            stub_over_chars=300,
            fold_prose=True,
            pointer_source=str(source),
        )
        return result

    def test_a_39k_estimate_with_a_95k_usage_is_not_not_needed(self):
        rows = self.loaded_rows(
            usage={
                "input_tokens": 5_000,
                "cache_read_input_tokens": 90_000,
                "cache_creation_input_tokens": 0,
            }
        )
        result = self.compact(rows)
        report = result.report
        self.assertEqual(report["real_context_tokens"], 95_000)
        self.assertEqual(report["calibration_basis"], "fallback:too-few-points")
        self.assertEqual(report["fit_points"], 1)
        self.assertEqual(report["fixed_overhead_tokens"], 45_000.0)
        self.assertEqual(report["conversation_slope"], 1.3)
        # chars/4 alone says "under the 70k ceiling": the old pass said
        # not-needed and never compacted.  The real figure is 95k, so it must.
        self.assertLess(report["est_tokens_before"], 70_000)
        self.assertGreater(report["est_tokens_before"], 35_000)
        self.assertNotEqual(result.reason, "no-elision-needed")
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(report["ceiling_met"])
        self.assertGreater(report["elided_blocks"], 0)
        self.assertLessEqual(report["calibrated_total_reload_tokens"], 70_000)
        self.assertGreater(report["predicted_reload_tokens_before"], 70_000)

    def test_without_a_usage_record_chars_per_token_is_the_fallback(self):
        rows = self.loaded_rows(usage=None)
        result = self.compact(rows)
        report = result.report
        self.assertIsNone(report["real_context_tokens"])
        self.assertEqual(report["calibration_basis"], "fallback:too-few-points")
        self.assertEqual(report["fit_points"], 0)
        self.assertEqual(report["conversation_slope"], 1.3)
        # The sparse-fit fallback exposes the fixed overhead explicitly; the
        # pass still folds the old tool output until the predicted total fits.
        self.assertTrue(result.ok, result.reason)
        self.assertTrue(report["ceiling_met"])
        self.assertGreater(report["elided_blocks"], 0)
        self.assertLessEqual(report["total_reload_tokens"], 70_000)
        self.assertEqual(
            report["calibrated_total_reload_tokens"], report["total_reload_tokens"]
        )

    def test_a_usage_before_the_last_boundary_never_calibrates(self):
        rows, boundary_position = boundary_rows(pre=2, post=2, pre_chars=400, post_chars=200)
        for index, row in enumerate(rows):
            message = row.get("message")
            if index >= boundary_position:
                continue
            if isinstance(message, dict) and message.get("role") == "assistant":
                message["usage"] = {"input_tokens": 300_000, "cache_read_input_tokens": 1}
        result = self.compact(rows)
        self.assertIsNone(result.report["real_context_tokens"])
        self.assertEqual(result.report["calibration_basis"], "fallback:too-few-points")
        self.assertEqual(result.report["fit_points"], 1)

    def test_five_usage_points_fit_fixed_overhead_and_slope(self):
        fit = oc.fit_reload_model(
            [(100.0, 45_200.0), (200.0, 45_400.0), (300.0, 45_600.0),
             (400.0, 45_800.0), (500.0, 46_000.0)],
            harness_tokens=1_000,
        )
        self.assertAlmostEqual(fit["fixed_overhead_tokens"], 45_000.0)
        self.assertAlmostEqual(fit["conversation_slope"], 2.0)
        self.assertEqual(fit["fit_points"], 5)
        self.assertAlmostEqual(fit["fit_residual_tokens"], 0.0)

    def test_round_19_f_is_measured_never_a_negative_intercept(self):
        """The live seat of 2026-12-01: points far above the folded size made the
        least-squares intercept -43k and predicted 68,925 for a resume that
        billed 131,448.  With F measured (33,147) only the slope is fitted, and
        the prediction at the folded size lands on the bill."""
        points = [(69_023.0, 150_467.0), (154_999.0, 262_462.0),
                  (207_628.0, 370_221.0), (251_978.0, 461_157.0),
                  (301_605.0, 554_553.0)]
        fit = oc.fit_reload_model(points, harness_tokens=16_950, fixed_overhead_tokens=33_147)
        self.assertEqual(fit["fixed_overhead_tokens"], 33_147.0)
        self.assertTrue(fit["fixed_overhead_measured"])
        predicted = fit["fixed_overhead_tokens"] + fit["conversation_slope"] * 55_852
        self.assertLess(abs(predicted - 132_222) / 132_222, 0.05)
        # never below the measured harness, and never fitted when unmeasured
        low = oc.fit_reload_model(points, harness_tokens=16_950, fixed_overhead_tokens=5_000)
        self.assertEqual(low["fixed_overhead_tokens"], 16_950.0)
        unmeasured = oc.fit_reload_model(points, harness_tokens=16_950)
        self.assertEqual(unmeasured["fixed_overhead_tokens"], 45_000.0)
        self.assertFalse(unmeasured["fixed_overhead_measured"])


class ReloadUsageReceiptTests(unittest.TestCase):
    def test_reload_archives_old_usage_without_changing_messages_or_graph(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = chain_rows(length=4)
            receipt = {"input_tokens": 975580, "output_tokens": 12,
                       "cache_read_input_tokens": 888000}
            rows[-1]["message"]["usage"] = receipt
            rows[-1]["message"]["content"].append(
                {"type": "thinking", "thinking": "retained", "signature": "unchanged"})
            path = root / "source.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            original = path.read_bytes()
            installed = oc.install_as_session(path, root, str(uuid.uuid4()))
            loaded = oc.load_records(installed)
            self.assertNotIn("usage", loaded[-1]["message"])
            self.assertEqual(loaded[-1]["_offline_compaction_usage"], receipt)
            self.assertEqual(loaded[-1]["message"]["content"], rows[-1]["message"]["content"])
            self.assertEqual(oc.parent_chain(loaded), oc.parent_chain(rows))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(installed.stat().st_mode & 0o777, 0o600)

    def test_late_tail_receipt_is_archived_before_reload_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "derived.jsonl"
            rows = chain_rows(length=4)
            rows[-1]["message"]["usage"] = {"input_tokens": 990000}
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            oc.archive_session_usage(path)
            first = path.read_bytes()
            self.assertEqual(oc.load_records(path)[-1]["_offline_compaction_usage"],
                             {"input_tokens": 990000})
            oc.archive_session_usage(path)
            self.assertEqual(path.read_bytes(), first)

    def test_receipt_collision_refuses_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "derived.jsonl"
            rows = chain_rows(length=2)
            rows[-1]["message"]["usage"] = {"input_tokens": 990000}
            rows[-1]["_offline_compaction_usage"] = {"input_tokens": 20}
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                oc.archive_session_usage(path)
            self.assertEqual(path.read_bytes(), before)


class AppendedTailTests(unittest.TestCase):
    """R-0070 (round 15): a pass finishes over records APPENDED mid-pass.

    A mail-woken seat writes new records while the local pass runs.  When the
    copy is still a byte-exact prefix of the source the new tail is carried
    unchanged; a modified prefix still abandons.
    """

    SESSION = "123e4567-e89b-42d3-a456-426614174000"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def write(self, rows, name):
        path = self.dir / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def compacted(self):
        rows = chain_rows(length=10)
        for row in rows:
            row["sessionId"] = self.SESSION
        source = self.write(rows, "src.jsonl")
        copy = self.dir / "copy.jsonl"
        copy.write_bytes(source.read_bytes())
        out = self.dir / "compacted.jsonl"
        result = oc.compact(
            source, out, self.dir / "archive",
            ceiling_tokens=1500, harness={"harness_tokens": 1000},
            keep_recent_records=1, stub_over_chars=300, fold_prose=True,
            pointer_source=str(source),
        )
        self.assertTrue(result.ok, result.reason)
        return rows, source, copy, out

    def appended(self, rows, count=3, session_id="99999999-9999-4999-8999-999999999999"):
        tail = []
        parent = rows[-1]["uuid"]
        for index in range(count):
            row = record(
                "user" if index % 2 == 0 else "assistant",
                "user" if index % 2 == 0 else "assistant",
                [{"type": "text", "text": "appended %d " % index + "z" * 200}],
                parent, sessionId=session_id,
            )
            tail.append(row)
            parent = row["uuid"]
        return tail

    def test_appended_records_are_carried_unchanged_and_linked(self):
        rows, source, copy, out = self.compacted()
        kept = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        tail = self.appended(rows)
        with source.open("a", encoding="utf-8") as handle:
            for row in tail:
                handle.write(json.dumps(row) + "\n")
        check = oc.extend_compacted_with_appended_tail(out, copy, source)
        self.assertTrue(check["ok"], check["reason"])
        self.assertEqual(check["appended"], 3)
        written = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(written[: len(kept)], kept)
        self.assertEqual([row["uuid"] for row in written[len(kept):]], [row["uuid"] for row in tail])
        for actual, expected in zip(written[len(kept):], tail):
            # the tail is carried UNCHANGED, byte-exact in its text
            self.assertEqual(actual["message"]["content"], expected["message"]["content"])
            self.assertEqual(actual["type"], expected["type"])
            self.assertEqual(actual["sessionId"], kept[-1]["sessionId"])
        # linked to the compacted chain's last record
        self.assertEqual(written[len(kept)]["parentUuid"], kept[-1]["uuid"])
        chain = oc.parent_chain(written)
        self.assertEqual(len(chain), len({row["uuid"] for row in written}))
        self.assertEqual(chain[0], tail[-1]["uuid"])
        # a second call for the same pass appends nothing twice
        once = out.read_bytes()
        again = oc.extend_compacted_with_appended_tail(out, copy, source)
        self.assertTrue(again["ok"], again["reason"])
        self.assertEqual(again["appended"], 0)
        self.assertEqual(out.read_bytes(), once)
        self.assertEqual(len(oc.load_records(out)), len(kept) + 3)

    def test_a_modified_prefix_still_abandons(self):
        rows, source, copy, out = self.compacted()
        before = out.read_bytes()
        text = source.read_text(encoding="utf-8")
        source.write_text("X" + text[1:], encoding="utf-8")
        check = oc.extend_compacted_with_appended_tail(out, copy, source)
        self.assertFalse(check["ok"])
        self.assertEqual(check["reason"], "source-prefix-differs")
        self.assertEqual(out.read_bytes(), before)

    def test_an_unchanged_source_reports_nothing_to_carry(self):
        _rows, source, copy, out = self.compacted()
        check = oc.extend_compacted_with_appended_tail(out, copy, source)
        self.assertTrue(check["ok"], check["reason"])
        self.assertEqual(check["appended"], 0)
        self.assertEqual(check["reason"], "source-unchanged")

    def test_parallel_tool_tail_with_uuidless_progress_is_adopted(self):
        rows, source, copy, out = self.compacted()
        kept = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        attachment = rows[-1]["uuid"]
        assistant = record(
            "assistant",
            "assistant",
            [
                {"type": "tool_use", "id": "toolu_parallel_%d" % index,
                 "name": "Bash", "input": {"command": "work-%d" % index}}
                for index in range(3)
            ],
            attachment,
            sessionId="tail-session",
        )
        assistant["message"]["id"] = "msg_parallel"
        results = [
            record(
                "user",
                "user",
                [{"type": "tool_result", "tool_use_id": "toolu_parallel_%d" % index,
                  "content": "result-%d" % index}],
                assistant["uuid"],
                sessionId="tail-session",
            )
            for index in range(3)
        ]
        progress = {
            "type": "progress",
            "parentUuid": assistant["uuid"],
            "sessionId": "tail-session",
            "data": {"status": "working"},
        }
        tail = [assistant, *results, progress]
        with source.open("a", encoding="utf-8") as handle:
            for row in tail:
                handle.write(json.dumps(row) + "\n")

        check = oc.extend_compacted_with_appended_tail(out, copy, source)
        self.assertTrue(check["ok"], check["reason"])
        self.assertEqual(check["appended"], 5)
        self.assertEqual(check["appended_uuids"], [assistant["uuid"]] + [row["uuid"] for row in results])
        written = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        expected = [dict(row) for row in tail]
        for row in expected:
            if "sessionId" in row:
                row["sessionId"] = kept[-1]["sessionId"]
        compacted_tail = next(
            row["uuid"] for row in reversed(kept)
            if isinstance(row.get("uuid"), str) and row["uuid"]
        )
        for row in expected:
            if row.get("parentUuid") == attachment:
                row["parentUuid"] = compacted_tail
        self.assertEqual(written[-len(expected):], expected)
        self.assertNotIn("uuid", written[-1])
        self.assertTrue(all(row["parentUuid"] == assistant["uuid"] for row in written[-4:-1]))
        chain = oc.parent_chain(written)
        existing_chain = oc.parent_chain(kept)
        self.assertEqual(chain[-len(existing_chain):], existing_chain)
        self.assertIn(assistant["uuid"], chain)
        self.assertIn(results[-1]["uuid"], chain)

        once = out.read_bytes()
        again = oc.extend_compacted_with_appended_tail(out, copy, source)
        self.assertTrue(again["ok"], again["reason"])
        self.assertEqual(again["appended"], 0)
        self.assertEqual(out.read_bytes(), once)
        self.assertEqual(len(oc.load_records(out)), len(kept) + len(tail))


    def _round_20_tail_fixture(self, with_progress=False):
        old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
        message = record("user", "user", "sample", None, sessionId=old_id)
        progress = {"type": "progress", "sessionId": old_id,
                    "parentUuid": message["uuid"],
                    "data": {"type": "bash_progress", "output": "same"}}
        copied = [message, progress] if with_progress else [message]
        source, copy, compacted = [self.dir / name for name in ("tail-source.jsonl", "tail-copy.jsonl", "tail-compacted.jsonl")]
        for path in (source, copy, compacted):
            path.write_text("".join(json.dumps(row) + "\n" for row in copied), encoding="utf-8")
        installed = oc.install_as_session(compacted, self.dir, new_id)
        return source, copy, installed, message, progress

    def test_round_20_uuidless_prefix_overlap_refuses_without_losing_new_record(self):
        source, copy, installed, message, progress = self._round_20_tail_fixture(with_progress=True)
        with source.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(progress) + "\n")
        before, original = installed.read_bytes(), source.read_bytes()
        result = oc.extend_compacted_with_appended_tail(installed, copy, source)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "ambiguous-uuidless-tail-overlap")
        self.assertEqual(installed.read_bytes(), before)
        self.assertEqual(source.read_bytes(), original)

    def test_round_20_tail_cannot_reuse_an_immutable_copy_uuid(self):
        source, copy, installed, message, progress = self._round_20_tail_fixture()
        with source.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(message) + "\n")
        before, original = installed.read_bytes(), source.read_bytes()
        result = oc.extend_compacted_with_appended_tail(installed, copy, source)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "tail-uuid-reused-from-copy")
        self.assertEqual(installed.read_bytes(), before)
        self.assertEqual(source.read_bytes(), original)

    def test_round_20_new_uuidless_tail_is_kept_and_ambiguous_retry_refuses(self):
        source, copy, installed, message, progress = self._round_20_tail_fixture()
        with source.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(progress) + "\n")
        first = oc.extend_compacted_with_appended_tail(installed, copy, source)
        self.assertTrue(first["ok"], first["reason"])
        self.assertEqual(first["appended"], 1)
        before = installed.read_bytes()
        written = oc.load_records(installed)
        self.assertEqual(written[-1]["data"], progress["data"])
        self.assertNotIn("uuid", written[-1])
        again = oc.extend_compacted_with_appended_tail(installed, copy, source)
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "ambiguous-uuidless-tail-overlap")
        self.assertEqual(installed.read_bytes(), before)



if __name__ == "__main__":
    unittest.main()
