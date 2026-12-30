#!/usr/bin/env python3
"""Deterministic, provider-free compaction of a Claude session transcript copy.

This is the engine behind ``CLAUDE_IDLE_COMPACT_MODE=deterministic`` in
claude-warm.  It never calls a provider, never injects ``/compact`` and never
touches a live transcript: it reads a COPY, writes a new file, and archives plus
indexes every byte it elides BEFORE that byte leaves the context.

Policy:

  * the last ``keep_recent_records`` records are untouched, whatever their size;
  * elsewhere, a ``tool_result`` block whose text exceeds ``stub_over_chars`` may
    be replaced by a POINTER, never silently deleted (ruling R-0032): the
    replacement names the source transcript path, the 1-based JSONL line of that
    record and the original character count, so the agent can always walk back
    to the full text.  The source transcript is never deleted, so a pointer
    always resolves;
  * user and assistant text is never modified, only tool output;
  * uuid, parentUuid, timestamps, types and record order are never touched.

``STUB_TEMPLATE`` still holds the legacy bare stub of
FORGE/scripts/context_retention/compact_offline.py because that standalone tool
emits it and test-offline-compact-mode.py pins text-extraction parity against
it; this engine writes ``POINTER_TEMPLATE``.

Four rules the standalone tool's CLI cannot express, and that this path exists
to enforce:

  1. **Index before elision.**  Every elided block gets a durable FTS5 row (plus
     a sha256 line in ``elided-index.jsonl``) COMMITTED before the record is
     rewritten.  If the index write fails the pass aborts and the partial output
     is removed: nothing leaves the context without a searchable copy.
  2. **A hard post-compaction ceiling** (default 70_000 tokens).  The keep-set
     is ordered by a relevance selector when one answers, otherwise by recency
     (the deterministic fallback).  If the keep-set is still over the ceiling,
     the lowest-relevance candidates are elided until it is under -- or the pass
     refuses to ship at all.  A session over the ceiling is never installed.
  3. **A labelled selector.**  A Decider ranker (Honey first, Kikin second) may
     order the keep-set; its absence or failure is recorded as ``fallback`` in
     the report and in the supervisor's log.  A selector can only reorder
     elision; it cannot authorise dropping unindexed content or breaching the
     ceiling, and it never touches human text.

Token accounting is explicit: ``chars / chars_per_token`` over message text,
with the assumption printed in the report.  No provider tokenizer is invoked.
That estimate is NOT the truth, though (round 16, R-0069): measured against
real turns it carries a fixed seat overhead for the system prompt, tool schemas,
MCP and harness, plus a conversation-dependent slope.  Each assistant usage
record supplies one point; a least-squares fit predicts ``F + a * est`` after
the fold.  With too few points the safe fallback is ``F = max(harness, 45k)``
and ``a = 1.3``.  An output ships only when that predicted cold reload is under
the total ceiling; chars/4 remains the conversation estimate used by the fit.

  4. **The ceiling is a COLD-RELOAD total, not a transcript budget.**  A resume
     re-reads the harness -- one global instruction file, exactly ONE scope file
     (CLAUDE.md for Claude, AGENTS.md for Codex-style agents; HelmCortex OR
     DotCortex, never both), plus the skill/tool/MCP index estimate -- before it
     reads a single conversation token.  So the conversation is allowed only
     ``ceiling - harness_tokens``.  The harness is measured by
     ``resolve_harness`` / ``measure_harness`` (never a hardcoded 40K), the
     report prints the files it counted so the arithmetic is auditable, and an
     output whose harness + conversation total exceeds the ceiling is refused.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

STUB_TEMPLATE = "[tool output elided: {chars} chars, archived as {key}; first line: {first}]"
POINTER_TEMPLATE = (
    "[elided {chars:,} chars at line {line:,} of {name} \u2014 full text retained; "
    "read it or query the FTS index]"
)

DEFAULT_CEILING_TOKENS = 70_000
DEFAULT_CHARS_PER_TOKEN = 4.0
DEFAULT_KEEP_RECENT_RECORDS = 60
DEFAULT_STUB_OVER_CHARS = 400
DEFAULT_DECIDER_BUDGET_MS = 2_500
DEFAULT_DECIDER_MAX_QUESTIONS = 24
DEFAULT_DECIDER_EXCERPT_CHARS = 600

# Harness accounting (rule 4).  The four combinations below are the only ones a
# seat loads: one global instruction file plus exactly ONE scope file, chosen by
# agent family and scope.  Hermes carries its own harness and is excluded rather
# than modelled as a normal seat.
HARNESS_FAMILY_FILENAME = {"claude": "CLAUDE.md", "codex": "AGENTS.md"}
HARNESS_SCOPE_DIRECTORY = {"helmcortex": "HelmCortex", "dotcortex": "DotCortex"}
HARNESS_EXCLUDED_FAMILIES = frozenset({"hermes"})
HARNESS_SCHEMA = "dotcortex.harness-baseline.v1"
# Documented fallback ONLY when measurement is impossible (no global file, no
# scope file, or an unreadable one).  The measured pairs on this machine are
# ~10.6k (Claude/DotCortex) to ~16.4k (Codex/HelmCortex) tokens; 20k therefore
# over-reserves, which is the safe direction for a ceiling.
DEFAULT_HARNESS_ESTIMATE_TOKENS = 20_000

# The deployed approval gate ships placeholder URLs until a host is wired
# (all/.config/dotcortex/claude-approval-*.json); the same law applies here --
# never commit a real address, and treat a placeholder as "no endpoint".
KIKIN_PLACEHOLDER_URL = "http://YOUR_DECIDER_HOST/v1/systemone"

DECIDER_KEEP_QUESTION = (
    "Is this transcript item worth keeping verbatim in the agent's working "
    "context: does it carry facts, decisions or file state the agent still "
    "needs to continue its current work?"
)

UUID4_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


class ChainError(RuntimeError):
    """The parent chain of a transcript is broken (a resume would truncate)."""


@dataclass
class Candidate:
    """One elidable tool_result block (what the ceiling is allowed to drop)."""

    key: str
    position: int
    block_index: int
    chars: int
    uuid: str | None
    excerpt: str


@dataclass
class RankOutcome:
    """What a relevance selector produced, and how it failed if it did."""

    scores: dict[str, float] = field(default_factory=dict)
    selector: str = "fallback:no-selector"
    status: str = "unavailable"
    endpoint: str | None = None
    latency_ms: int = 0
    answered: int = 0

    @property
    def usable(self) -> bool:
        return bool(self.scores)


@dataclass
class CompactResult:
    ok: bool
    reason: str | None
    report: dict
    out_path: Path | None = None
    index_path: Path | None = None


# --------------------------------------------------------------------------
# text extraction -- same rules as compact_offline.py
# --------------------------------------------------------------------------


PROSE_BLOCK_TYPES = ("text", "tool_use")


def block_text(part: dict) -> str:
    """The text a block carries, whatever kind of block it is.

    Tool output lives in ``content``; prose lives in ``text``; a tool call's
    arguments live in ``input``.  Folding an old prose turn or an old tool call
    needs all three, so the extractor speaks for all three instead of pretending
    every block is a tool result.
    """
    kind = part.get("type")
    if kind == "tool_result":
        return text_of_part(part)
    if kind == "text":
        value = part.get("text")
        return value if isinstance(value, str) else ""
    if kind == "tool_use":
        return json.dumps(part.get("input") or {}, ensure_ascii=False, sort_keys=True)
    return ""


def staged_stub(part: dict, stub: str) -> dict:
    """The block with its text replaced by a pointer, in the field that held it.

    A tool_result keeps its ``content`` key, a text block keeps ``text``, and a
    tool call keeps a structurally valid ``input`` whose only member is the
    pointer -- so the record still parses as a tool call while carrying no prose.
    """
    kind = part.get("type")
    out = {key: value for key, value in part.items()}
    if kind == "tool_use":
        out["input"] = {"_elided_pointer": stub}
        return out
    if kind == "text":
        out["text"] = stub
        return out
    out.pop("content", None)
    out["content"] = stub
    return out


RANGE_PLACEHOLDER_TEMPLATE = "[in range {gid}]"


def range_placeholder(gid: str) -> str:
    """The minimal NON-EMPTY stand-in a folded range member keeps (R-0069).

    Measured on a real resumed session (round 10, F1): a folded member emptied
    to ``""`` or ``[]`` makes ``claude --resume`` fail its first turn with
    API 400 "user messages must have non-empty content", so no folded member
    may ever be empty.  The budget loop measures these placeholders like any
    other text.
    """
    return RANGE_PLACEHOLDER_TEMPLATE.format(gid=gid)


def placeholder_part(part: object, placeholder: str) -> object:
    """One folded block's minimal non-empty stand-in, keeping the block KIND
    valid for the loader and the API: a text block keeps ``text``, a tool call
    keeps its id and name with ``input`` {}, a tool result keeps its
    ``tool_use_id`` with the placeholder as ``content``, thinking keeps its
    signature with the placeholder as ``thinking``; any other block collapses
    to a single text placeholder block."""
    if not isinstance(part, dict):
        return {"type": "text", "text": placeholder}
    kind = part.get("type")
    if kind == "tool_use":
        out = {key: value for key, value in part.items() if key != "input"}
        out["input"] = {}
        return out
    if kind == "tool_result":
        out = {key: value for key, value in part.items() if key != "content"}
        out["content"] = placeholder
        return out
    if kind == "text":
        out = dict(part)
        out["text"] = placeholder
        return out
    if kind == "thinking":
        out = dict(part)
        out["thinking"] = placeholder
        return out
    return {"type": "text", "text": placeholder}


def text_of_part(part: dict) -> str:
    content = part.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(x.get("text", "") for x in content if isinstance(x, dict))
    return ""


CONTEXT_RECORD_TYPES = ("user", "assistant")

# Attachment records Claude Code writes beside the conversation that it can
# rebuild itself: it loads fresh copies of CLAUDE.md, the skill listing and the
# tool definitions on every resume and then ALSO re-reads these old ones, so a
# long session carries the same bulk several times.  Measured on a real 5,000-record
# session (2026-11-26): dropping 104 of them took the resumed context from about
# 326,000 to about 150,000 tokens with every probe answer still right.  Emptying
# their content instead made it worse (Claude re-loads what it believes missing),
# so a ledger attachment is archived whole and the RECORD is removed.  Anything
# that can hold a human word (queued_command, hook_additional_context,
# edited_text_file, file) is not on this list and is never dropped.
LEDGER_ATTACHMENT_TYPES = frozenset(
    {
        "instructions",
        "invoked_skills",
        "prompt_snapshot",
        "skill_listing",
        "hook_success",
        "deferred_tools_delta",
        "mcp_instructions_delta",
        "agent_listing_delta",
    }
)

# Only native plain-text fields may become archive pointers. File attachments
# also carry image/PDF base64, paths and structural metadata: preserving JSON
# value types alone does not preserve their native meaning (round-19 review).
# Whole payloads are archived first; fields outside the allowlist stay exact.
FOLDABLE_ATTACHMENT_TYPES = frozenset({"hook_additional_context", "file"})
ATTACHMENT_FOLD_MIN_CHARS = 200
ATTACHMENT_FOLD_STUB = (
    "[folded attachment, {chars:,} chars at line {line:,} of {name}; "
    "byte-exact in the index as {key}]"
)


def fold_attachment_payload(payload, stub: str, min_chars: int = ATTACHMENT_FOLD_MIN_CHARS):
    """Copy and fold documented native text fields, never arbitrary strings.

    Native paths: hook_additional_context.content[*], file.content.file.content
    (text), and notebook file.cells[*].source / outputs[*].text. Encoded image,
    PDF and notebook display data, identities, paths and unknown shapes remain
    verbatim. The caller archives the complete original before using this copy.
    """
    def text(value):
        if isinstance(value, str):
            return stub if len(value) > min_chars else value
        if isinstance(value, list) and all(isinstance(part, str) for part in value):
            return [stub if len(part) > min_chars else part for part in value]
        return value

    if not isinstance(payload, dict):
        return payload
    if payload.get("type") == "hook_additional_context":
        content = payload.get("content")
        if not isinstance(content, list) or not all(isinstance(part, str) for part in content):
            return payload
        return {**payload, "content": text(content)}
    if payload.get("type") != "file":
        return payload
    content = payload.get("content")
    if not isinstance(content, dict) or not isinstance(content.get("file"), dict):
        return payload
    file = content["file"]
    if content.get("type") == "text" and isinstance(file.get("content"), str):
        folded_file = {**file, "content": text(file["content"])}
    elif content.get("type") == "notebook" and isinstance(file.get("cells"), list):
        cells = []
        for cell in file["cells"]:
            if not isinstance(cell, dict):
                cells.append(cell)
                continue
            folded_cell = dict(cell)
            if "source" in cell:
                folded_cell["source"] = text(cell["source"])
            if isinstance(cell.get("outputs"), list):
                folded_cell["outputs"] = [
                    {**output, "text": text(output["text"])}
                    if isinstance(output, dict) and "text" in output else output
                    for output in cell["outputs"]
                ]
            cells.append(folded_cell)
        folded_file = {**file, "cells": cells}
    else:
        return payload
    return {**payload, "content": {**content, "file": folded_file}}


def attachment_payload(record: dict) -> dict | None:
    """The attachment body of an attachment record, else None."""
    if record.get("type") != "attachment":
        return None
    payload = record.get("attachment")
    return payload if isinstance(payload, dict) else None


def attachment_chars(record: dict) -> int:
    """Characters an attachment record puts in front of the model on resume."""
    payload = attachment_payload(record)
    return 0 if payload is None else len(json.dumps(payload))


def is_context_record(record: dict) -> bool:
    """True when the model reads this record on resume.

    A transcript also carries records a logging mod wrote beside the
    conversation (api-request-blob, api-request, api-request-shape, ...). They
    have a ``message`` field, but they are not conversation: counting them fills
    the ceiling with text the model never loads, and an index stub placed in one
    of them is a pointer the model cannot read. A record with no type is treated
    as conversation, so older fixtures keep working.
    """
    kind = record.get("type")
    return kind is None or kind in CONTEXT_RECORD_TYPES


def all_text(record: dict) -> int:
    """Every character of message text in this record, tool output included.

    Zero for a record the model does not read (see is_context_record)."""
    if not is_context_record(record):
        return 0
    message = record.get("message")
    if not isinstance(message, dict):
        return 0
    content = message.get("content")
    if isinstance(content, str):
        return len(content)
    total = 0
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use":
                # A tool call's arguments are prose the model reads back too.
                total += len(block_text(part))
            elif isinstance(part.get("text"), str):
                total += len(part["text"])
            else:
                total += len(text_of_part(part))
    return total


def human_text(record: dict) -> str:
    """Only the words a human or the assistant typed: tool output excluded."""
    message = record.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    chunks = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") != "tool_result":
                if isinstance(part.get("text"), str):
                    chunks.append(part["text"])
    return "\n".join(chunks)


def estimate_tokens(chars: int, chars_per_token: float = DEFAULT_CHARS_PER_TOKEN) -> int:
    if chars_per_token <= 0:
        chars_per_token = DEFAULT_CHARS_PER_TOKEN
    return int(round(chars / chars_per_token))


def tokenizer_label(chars_per_token: float) -> str:
    return "chars/{:g}".format(chars_per_token)


USAGE_TOKEN_KEYS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def newest_usage_tokens(
    records: list[dict], visible=None,
) -> tuple[int | None, str]:
    """The REAL context the seat was billed for on its newest assistant turn.

    R-0069 (round 15, Bunta's audit): ``chars / 4`` over message text omits the
    fixed system/tool/harness overhead.  The newest assistant record remains a
    useful real-context receipt, but fitting uses every usable assistant usage
    point below.

    Only loader-visible positions are searched (the caller passes the resume
    view), so a usage record from before the last ``compact_boundary`` is not
    used as the newest real-context receipt.  Returns (tokens, basis).
    """
    positions = sorted(visible) if visible is not None else list(range(len(records)))
    for position in reversed(positions):
        if position < 0 or position >= len(records):
            continue
        message = records[position].get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        total = 0
        seen = False
        for key in USAGE_TOKEN_KEYS:
            value = usage.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                continue
            total += value
            seen = True
        if seen:
            return total, "usage:newest-assistant"
    return None, "fallback:chars-per-token"


def usage_fit_points(
    records: list[dict], chain: list[str], chars_per_token: float,
) -> tuple[list[tuple[float, float]], str]:
    """Return (estimated conversation, real usage) points for the reload fit.

    Claude's usage counters include a fixed seat overhead as well as the
    transcript.  Fit that relationship from the assistant records in this
    transcript instead of multiplying the whole estimate by the newest ratio.
    Points after the newest foreground compact boundary are preferred because
    those are the records a fresh resume loads.  If there are fewer than five
    such points, all available assistant usage points are used, preserving the
    evidence rather than pretending a sparse fit is precise.
    """
    by_uuid = {
        record.get("uuid"): position
        for position, record in enumerate(records)
        if isinstance(record.get("uuid"), str) and record.get("uuid")
    }
    ordered = [by_uuid[uuid] for uuid in reversed(chain) if uuid in by_uuid]
    boundary_index = None
    for index, position in enumerate(ordered):
        record = records[position]
        if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
            boundary_index = index
    cumulative_all = 0
    cumulative_after_boundary = 0
    all_points: list[tuple[float, float]] = []
    post_points: list[tuple[float, float]] = []
    for index, position in enumerate(ordered):
        record = records[position]
        chars = all_text(record) + attachment_chars(record)
        cumulative_all += chars
        if boundary_index is None or index >= boundary_index:
            cumulative_after_boundary += chars
        message = record.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(message, dict) or message.get("role") != "assistant" or not isinstance(usage, dict):
            continue
        real = 0
        seen = False
        for key in USAGE_TOKEN_KEYS:
            value = usage.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                continue
            real += value
            seen = True
        if not seen:
            continue
        estimate_all = float(estimate_tokens(cumulative_all, chars_per_token))
        all_points.append((estimate_all, float(real)))
        if boundary_index is None or index >= boundary_index:
            estimate_after = float(estimate_tokens(cumulative_after_boundary, chars_per_token))
            post_points.append((estimate_after, float(real)))
    if len(post_points) >= 5:
        return post_points, "post-boundary"
    if all_points:
        return all_points, "all-points-sparse-post-boundary"
    return [], "fallback:no-usage-points"


FALLBACK_FIXED_OVERHEAD_TOKENS = 45_000
FALLBACK_CONVERSATION_SLOPE = 1.3
MIN_CONVERSATION_SLOPE = 1.0


def fit_reload_model(
    points: list[tuple[float, float]],
    harness_tokens: int,
    fixed_overhead_tokens: int | None = None,
) -> dict[str, object]:
    """Predict ``real = F + a * estimated`` with F MEASURED, fitting only ``a``.

    Round 19 (R-0069 live acceptance, 2026-12-01): F is never a regression
    intercept.  On a real 28 MB seat the least-squares intercept came out at
    -43,364 because every usage point lies far above the size a fold produces
    (69k-301k est), and the line extrapolated down to the folded 56k
    predicted 68,925 where the resume billed 131,448.  A fresh one-turn session
    in the same configuration measured F = 33,147, and F + 1.74 * est predicted
    that resume within 2%.  So F comes from a measurement of the seat
    (``fixed_overhead_tokens``), never below the measured harness, and without
    one the mandated fallback max(harness, 45k) stands.  The slope is then the
    least-squares fit through ``(est, real - F)``, floored at 1.0, because
    chars/4 has never over-counted a measured seat.
    """
    measured = fixed_overhead_tokens is not None and int(fixed_overhead_tokens) > 0
    if measured:
        fixed = float(max(int(fixed_overhead_tokens), int(harness_tokens)))
        basis = "measured-F"
    else:
        fixed = float(max(int(harness_tokens), FALLBACK_FIXED_OVERHEAD_TOKENS))
        basis = "fallback-F"
    usable = [(x, y) for x, y in points if x > 0 and y > 0]
    if len(usable) < 2:
        # One point is not a slope: the mandated sparse fallback stands.
        return {
            "fixed_overhead_tokens": fixed,
            "conversation_slope": FALLBACK_CONVERSATION_SLOPE,
            "fit_points": len(points),
            "fit_residual_tokens": None,
            "fit_basis": "fallback:too-few-points",
            "fixed_overhead_measured": measured,
        }
    slope = sum(x * (y - fixed) for x, y in usable) / sum(x * x for x, _ in usable)
    floored = slope < MIN_CONVERSATION_SLOPE
    slope = max(slope, MIN_CONVERSATION_SLOPE)
    residual = math.sqrt(
        sum((y - (fixed + slope * x)) ** 2 for x, y in usable) / len(usable)
    )
    return {
        "fixed_overhead_tokens": fixed,
        "conversation_slope": slope,
        "fit_points": len(usable),
        "fit_residual_tokens": residual,
        "fit_basis": basis + (":slope-floored" if floored else ":slope-fit"),
        "fixed_overhead_measured": measured,
    }


# --------------------------------------------------------------------------
# transcript IO and chain integrity
# --------------------------------------------------------------------------


def load_records_with_lines(path: Path) -> list[tuple[int, dict]]:
    """Read a JSONL transcript as (1-based line number, record) pairs.

    The line number is the PHYSICAL line in the file, because that is what a
    pointer stub promises the agent.  Blank lines are skipped but never
    renumbered: a pointer to line 3,412 must name line 3,412 of the file on
    disk, so the numbering can never drift from what ``readline`` reports.
    """
    rows: list[tuple[int, dict]] = []
    torn: list[tuple[int, str, ValueError]] = []
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, start=1):
            if line.strip():
                try:
                    rows.append((number, json.loads(line)))
                except ValueError as error:
                    torn.append((number, line, error))
    return bridge_torn_lines(rows, torn) if torn else rows


# Claude Code can interleave two appends and leave a line that is not JSON
# (Fable, 5 Dec 2026: one such line in 16,736 stopped every compaction).
TORN_LINE_LIMIT = 3
TORN_CHILD_WINDOW = 20
_TORN_HEAD = re.compile(r'^\{"parentUuid":"([0-9a-f][0-9a-f-]*)"')
_TORN_METADATA = re.compile(r'^\{"type":"(?!user"|assistant"|system"|attachment")')


def bridge_torn_lines(rows: list[tuple[int, dict]], torn: list) -> list[tuple[int, dict]]:
    """Mend a few torn lines in memory; the file is never touched.

    A torn chain record becomes a stub carrying the uuid its child names, at
    the same physical line.  A tool_result whose call was destroyed becomes
    plain text.  Anything else re-raises the parse error.
    """
    if len(torn) > TORN_LINE_LIMIT:
        raise torn[0][2]
    known = {record.get("uuid") for _n, record in rows if record.get("uuid")}
    dangling: dict[str, tuple[int, dict]] = {}
    for number, record in rows:
        parent = record.get("parentUuid")
        if parent and parent not in known:
            dangling.setdefault(parent, (number, record))
    stubs: list[tuple[int, dict]] = []
    for number, line, error in torn:
        if not line.endswith("\n"):
            raise error  # still being written
        head = _TORN_HEAD.match(line)
        near = sorted(
            (child_number, missing)
            for missing, (child_number, _child) in dangling.items()
            if number < child_number <= number + TORN_CHILD_WINDOW
        )
        if head is None:
            # A metadata head may carry a spliced chain record: skip it only
            # when no child nearby is left without its parent.
            if _TORN_METADATA.match(line) and not near:
                continue
            raise error
        if head.group(1) not in known or not near:
            raise error
        missing = near[0][1]
        child = dangling.pop(missing)[1]
        stub = {
            "parentUuid": head.group(1), "isSidechain": bool(child.get("isSidechain")),
            "type": "system", "subtype": "informational", "level": "info", "isMeta": False,
            "content": f"One record was lost here to a torn write (source line {number}).",
            "uuid": missing,
        }
        for key in ("timestamp", "sessionId", "cwd", "version", "gitBranch", "userType", "entrypoint"):
            if key in child:
                stub[key] = child[key]
        stubs.append((number, stub))

    def blocks(record: dict) -> list:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return content if isinstance(content, list) else []

    calls = {
        block.get("id") for _n, record in rows if record.get("type") == "assistant"
        for block in blocks(record)
        if isinstance(block, dict) and block.get("type") == "tool_use"
    }
    first = torn[0][0]
    for number, record in rows:
        if not first < number <= torn[-1][0] + TORN_CHILD_WINDOW:
            continue
        content = blocks(record)
        for index, block in enumerate(content):
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") not in calls:
                body = block.get("content")
                if not isinstance(body, str):
                    body = json.dumps(body, ensure_ascii=False)
                content[index] = {"type": "text", "text": "[Output of a tool call lost to a torn write]\n" + body}
                record.pop("toolUseResult", None)
                record.pop("sourceToolAssistantUUID", None)
    return sorted(rows + stubs, key=lambda pair: pair[0])


def load_records(path: Path) -> list[dict]:
    return [record for _number, record in load_records_with_lines(path)]


def parent_chain(records: list[dict]) -> list[str]:
    """Walk parentUuid from the newest uuid-bearing record to the root.

    Returns uuids newest-first.  Raises ChainError when a parent is missing or
    the graph cycles: a compacted copy that cannot reproduce the chain would
    resume with a truncated history, so the caller must refuse.
    """
    by_uuid: dict[str, dict] = {}
    for record in records:
        value = record.get("uuid")
        if isinstance(value, str) and value:
            by_uuid[value] = record
    tail = None
    for record in reversed(records):
        value = record.get("uuid")
        if isinstance(value, str) and value:
            tail = value
            break
    if tail is None:
        return []
    chain = [tail]
    seen = {tail}
    node = by_uuid[tail]
    while True:
        parent = node.get("parentUuid")
        if parent in (None, ""):
            return chain
        if not isinstance(parent, str):
            raise ChainError("non-string parentUuid {!r} on {!r}".format(parent, node.get("uuid")))
        if parent not in by_uuid:
            raise ChainError("missing parent {!r} referenced by {!r}".format(parent, node.get("uuid")))
        if parent in seen:
            raise ChainError("parent cycle at {!r}".format(parent))
        seen.add(parent)
        chain.append(parent)
        node = by_uuid[parent]


def main_chain(records: list[dict]) -> tuple[list[str], list[dict]]:
    """The real chain, tolerating a trailing orphan fragment.

    Walk back from the newest uuid-bearing record exactly as parent_chain does.
    When that record's chain does not reach the root (a missing parent, a
    cycle), it is a trailing orphan: report it and try the next-newest, until
    one reaches the root. The chain is never shortened and nothing is dropped
    silently: every skipped record is returned with its position, role, uuid and
    the reason. When no record reaches the root, ChainError is raised as before.

    Returns (chain newest-first, orphans oldest-first).
    """
    positions = [
        position
        for position, record in enumerate(records)
        if isinstance(record.get("uuid"), str) and record.get("uuid")
    ]
    orphans: list[dict] = []
    for position in reversed(positions):
        try:
            chain = parent_chain(records[: position + 1])
        except ChainError as error:
            record = records[position]
            orphans.append(
                {
                    "position": position,
                    "type": record.get("type"),
                    "role": (record.get("message") or {}).get("role") if isinstance(record.get("message"), dict) else None,
                    "uuid": record.get("uuid"),
                    "parentUuid": record.get("parentUuid"),
                    "reason": str(error),
                    "excluded": True,
                }
            )
            continue
        orphans.reverse()
        return chain, orphans
    if not positions:
        return [], []
    raise ChainError(
        "no uuid-bearing record reaches the root; newest failure: {}".format(
            orphans[0]["reason"] if orphans else "unknown"
        )
    )


@dataclass(frozen=True)
class LoaderView:
    """Resume order and additional protected native dependencies by source position.

    ``boundary_uuid`` / ``anchor_uuid`` / ``preserved_uuids`` carry the same
    resolution at uuid level, so a caller can re-run this view on a REWRITTEN
    copy of the records and prove the resume shape did not move (D1b).
    """

    chain: tuple[int, ...]
    dependencies: frozenset[int]
    protected: frozenset[int]
    boundary_uuid: str | None = None
    anchor_uuid: str | None = None
    preserved_uuids: frozenset[str] = frozenset()
    # Every uuid the active boundary names (preserved, all-uuids and anchor).
    native_uuids: frozenset[str] = frozenset()

    @property
    def positions(self) -> frozenset[int]:
        return frozenset(self.chain) | self.dependencies


def _compact_preservation(
    metadata: dict, records: list[dict], positions: dict[str, int],
) -> tuple[str | None, list[str], list[str]]:
    listed = metadata.get("preservedMessages")
    if listed is not None:
        if not isinstance(listed, dict):
            raise ChainError("preservedMessages is not an object")
        primary = listed.get("uuids")
        auxiliary = listed.get("allUuids", [])
        if not isinstance(primary, list) or not isinstance(auxiliary, list):
            raise ChainError("preservedMessages UUID fields are not lists")
        if any(not isinstance(uuid, str) or not uuid for uuid in primary + auxiliary):
            raise ChainError("preservedMessages has an invalid UUID")
        return listed.get("anchorUuid"), primary, auxiliary

    segment = metadata.get("preservedSegment")
    if segment is None:
        return None, [], []
    if not isinstance(segment, dict):
        raise ChainError("preservedSegment is not an object")
    head, tail = segment.get("headUuid"), segment.get("tailUuid")
    if not isinstance(head, str) or not isinstance(tail, str) or not head or not tail:
        raise ChainError("preservedSegment has invalid endpoints")
    reverse = []
    seen = set()
    cursor = tail
    while isinstance(cursor, str) and cursor in positions and cursor not in seen:
        seen.add(cursor)
        reverse.append(cursor)
        if cursor == head:
            return segment.get("anchorUuid"), list(reversed(reverse)), []
        cursor = records[positions[cursor]].get("parentUuid")
    raise ChainError("preservedSegment tail does not reach its head")


def _context_dependencies(
    records: list[dict], positions: dict[str, int], chain: tuple[int, ...],
) -> frozenset[int]:
    """Conservatively count attached metadata and split tool response records."""
    def blocks(record, kind, field):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return {
            block[field] for block in content
            if isinstance(block, dict) and block.get("type") == kind
            and isinstance(block.get(field), str)
        } if isinstance(content, list) else set()

    def response(record):
        message = record.get("message")
        if record.get("type") != "assistant" or not isinstance(message, dict):
            return None
        identity = message.get("id")
        if isinstance(identity, str) and identity:
            return (identity, record.get("agentId"), bool(record.get("isSidechain")))
        return None

    children: dict[str, list[int]] = {}
    responses: dict[tuple, list[int]] = {}
    tool_results: dict[str, list[int]] = {}
    for position in positions.values():
        record = records[position]
        parent = record.get("parentUuid")
        if isinstance(parent, str) and record.get("type") in {"attachment", "system"}:
            children.setdefault(parent, []).append(position)
        response_id = response(record)
        if response_id is not None:
            responses.setdefault(response_id, []).append(position)
        for tool_id in blocks(record, "tool_result", "tool_use_id"):
            tool_results.setdefault(tool_id, []).append(position)

    seen = set(chain)
    queue = list(chain)
    while queue:
        record = records[queue.pop()]
        related = list(children.get(record.get("uuid"), ()))
        related.extend(responses.get(response(record), ()))
        for tool_id in blocks(record, "tool_use", "id"):
            related.extend(tool_results.get(tool_id, ()))
        for item in related:
            if item not in seen and not records[item].get("isSidechain"):
                seen.add(item)
                queue.append(item)
    return frozenset(seen.difference(chain))


def loader_visible_positions(
    records: list[dict], chain: list[str], excluded: set[int] | None = None,
) -> LoaderView:
    """Resolve the newest boundary and preserved tail without rewriting records.

    Native file resume prefers preservedMessages.uuids over the legacy segment.
    Auxiliary event IDs may be absent. Count and protect those still present.
    """
    skipped = excluded or set()
    positions = {
        record["uuid"]: position for position, record in enumerate(records)
        if position not in skipped and isinstance(record.get("uuid"), str) and record["uuid"]
    }
    if not chain:
        if any(all_text(record) or attachment_chars(record) for record in records):
            raise ChainError("conversation has no linked resume tip")
        return LoaderView((), frozenset(), frozenset())

    # The boundary is chosen only among records on the FOREGROUND chain: a
    # compact_boundary written on a sidechain record is ignored, not fatal
    # (the loader itself never resumes through a side branch).
    boundary = next(
        (positions[uuid] for uuid in chain
         if uuid in positions
         and records[positions[uuid]].get("type") == "system"
         and records[positions[uuid]].get("subtype") == "compact_boundary"), None,
    )
    auxiliary = []
    preserved = []
    anchor = None
    selection = list(reversed(chain))
    boundary_id = None
    if boundary is not None:
        boundary_record = records[boundary]
        boundary_id = boundary_record["uuid"]
        metadata = boundary_record.get("compactMetadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ChainError("compactMetadata is not an object")
        anchor, preserved, auxiliary = _compact_preservation(metadata or {}, records, positions)
        selection = selection[selection.index(boundary_id):]
        if (preserved or auxiliary) and (not isinstance(anchor, str) or anchor not in selection):
            raise ChainError("preserved messages have no foreground anchor")
        if len(preserved) != len(set(preserved)) or any(uuid not in positions for uuid in preserved):
            raise ChainError("preserved UUID is missing or repeated")
        if anchor in preserved or boundary_id in preserved:
            raise ChainError("preserved messages include their anchor or boundary")
        kept = set(preserved)
        selection = [uuid for uuid in selection if uuid not in kept]
        if preserved:
            insertion = selection.index(anchor) + 1
            selection[insertion:insertion] = preserved
        retained = kept | set(auxiliary)
        positions = {
            uuid: position for uuid, position in positions.items()
            if position >= boundary or uuid in retained
        }

    active = tuple(positions[uuid] for uuid in selection)
    if any(records[position].get("isSidechain") for position in active):
        raise ChainError("resume tip or preserved messages cross a sidechain")
    protected = {positions[uuid] for uuid in preserved + auxiliary if uuid in positions}
    if isinstance(anchor, str) and anchor in positions:
        protected.add(positions[anchor])
    dependencies = _context_dependencies(records, positions, active) | (protected - set(active))
    return LoaderView(
        active,
        frozenset(dependencies),
        frozenset(protected) | dependencies,
        boundary_uuid=boundary_id,
        anchor_uuid=anchor if isinstance(anchor, str) else None,
        preserved_uuids=frozenset(preserved),
        native_uuids=frozenset(preserved + auxiliary) | (
            frozenset({anchor}) if isinstance(anchor, str) else frozenset()),
    )


def repair_orphan_chain(lines: list[str]) -> tuple[list[str], list[dict]]:
    """Reconnect a trailing orphan fragment to the real tip by rewriting ONE parentUuid.

    Native Claude Code's failed /compact (a 5-hour-limited one, 17 Nov 2026) writes a
    record whose parentUuid names a uuid that no record defines. ``claude --resume``
    walks back from the newest record, stops at that dangling parent and loads only the
    fragment, dropping everything older. The repair sets the fragment's first record's
    parentUuid to the newest record that does reach the root (the real tip) and touches
    no other byte of the transcript.

    Takes raw lines (newlines kept) and returns (new lines, repairs). Returns the lines
    unchanged and an empty list when there is no orphan. Raises ChainError, changing
    nothing, when the damage is not exactly one fragment hanging off one missing uuid:
    a cycle, a second gap, a fragment whose members do not chain to its first record, or
    a line whose parentUuid cannot be rewritten with the result parsing to exactly the
    expected record.
    """
    live = [(index, line) for index, line in enumerate(lines) if line.strip()]
    records = [json.loads(line) for _index, line in live]
    chain, orphans = main_chain(records)
    if not orphans:
        return list(lines), []
    first = orphans[0]
    missing = first["parentUuid"]
    defined = {r.get("uuid") for r in records if isinstance(r.get("uuid"), str)}
    if not isinstance(missing, str) or not missing or missing in defined:
        raise ChainError("the first orphan is not hanging off a missing parent: {}".format(first["reason"]))
    fragment = {first["uuid"]}
    for orphan in orphans[1:]:
        if orphan["parentUuid"] not in fragment:
            raise ChainError(
                "orphan {!r} does not chain to the fragment's first record; more than one gap".format(orphan["uuid"])
            )
        fragment.add(orphan["uuid"])
    tip = chain[0]
    line_index = live[first["position"]][0]
    old = lines[line_index]
    needle = '"parentUuid":"{}"'.format(missing)
    if old.count(needle) < 1:
        raise ChainError("line {} does not carry {} in the compact form".format(line_index + 1, needle))
    new = old.replace(needle, '"parentUuid":"{}"'.format(tip), 1)
    expected = dict(records[first["position"]])
    expected["parentUuid"] = tip
    if json.loads(new) != expected:
        raise ChainError("line {}: the rewrite changed more than parentUuid; refusing".format(line_index + 1))
    repaired = list(lines)
    repaired[line_index] = new
    after_chain, after_orphans = main_chain([json.loads(line) for line in repaired if line.strip()])
    if after_orphans:
        raise ChainError("the repair did not reconnect the fragment; refusing")
    return repaired, [
        {
            "line": line_index + 1,
            "uuid": first["uuid"],
            "old_parentUuid": missing,
            "new_parentUuid": tip,
            "fragment_records": len(orphans),
            "chain_records": len(after_chain),
        }
    ]


def repair_orphan_chain_file(source: Path, out: Path) -> list[dict]:
    """Write a repaired copy of a transcript to ``out``; never edits ``source``.

    Returns the repairs made. Writes nothing when the chain is already whole. ``out``
    must be a different path from ``source``: swapping the repaired copy into place is
    the caller's act, done only while the seat that owns the session is stopped.
    """
    source, out = Path(source), Path(out)
    if out.resolve() == source.resolve():
        raise ChainError("refusing to repair in place: pass a different output path")
    with source.open("r", encoding="utf-8", newline="") as handle:
        lines = handle.readlines()
    repaired, report = repair_orphan_chain(lines)
    if not report:
        return []
    partial = out.with_name(out.name + ".partial")
    with partial.open("w", encoding="utf-8", newline="") as handle:
        handle.writelines(repaired)
    partial.replace(out)
    return report


SUMMARY_PREFIX = "This session is being continued from a previous conversation"


def newest_summary_position(records: list[dict], excluded: set[int] | None = None) -> int | None:
    """Position of the newest whole-string user record that is a carried summary."""
    skip = excluded or set()
    for position in range(len(records) - 1, -1, -1):
        if position in skip:
            continue
        record = records[position]
        if not is_context_record(record):
            continue
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.startswith(SUMMARY_PREFIX):
            return position
    return None


def identity_snapshot(records: list[dict]) -> list[tuple]:
    """The fields that must survive compaction byte-for-byte."""
    return [
        (record.get("uuid"), record.get("parentUuid"), record.get("timestamp"), record.get("type"))
        for record in records
    ]


# --------------------------------------------------------------------------
# index + archive
# --------------------------------------------------------------------------

INDEX_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS elided USING fts5("
    "key UNINDEXED, sha256 UNINDEXED, chars UNINDEXED, body)"
)

# A pointer may point at an INDEX OF POINTERS rather than at one block.  The
# group row is the summary the operator asked for: a collection of elided
# blocks described by task and project, so the stub itself says what it covers
# instead of being a bare "something was here".  Members are listed separately
# so a group stub can be expanded back into the individual pointers.
GROUP_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pointer_groups("
    "gid TEXT PRIMARY KEY, label TEXT, project TEXT, summary TEXT, "
    "chars INTEGER, blocks INTEGER, first_line INTEGER, last_line INTEGER)"
)
# The line of the source transcript each archived block came from.  A pointer
# names that line, so the reader has to find a block BY LINE; the record position
# in a key is not the line when the source has blank or skipped lines.
LINE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS elided_lines("
    "key TEXT PRIMARY KEY, line INTEGER)"
)
MEMBER_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pointer_group_members("
    "gid TEXT, key TEXT, line INTEGER, uuid TEXT, chars INTEGER, "
    "PRIMARY KEY (gid, key))"
)



class ElisionIndex:
    """Durable archive + FTS5 index of every elided block.

    ``add`` is the only mutation and it is synchronous (``PRAGMA
    synchronous=FULL``), so the caller may rewrite the record only after ``add``
    returns.  That ordering is the "nothing is dropped unless its index entry
    exists first" rule, and it is what test-offline-compact-mode.py asserts.
    """

    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.directory, 0o700)
        self.index_path = self.directory / "elided-index.jsonl"
        self.database_path = self.directory / "elided.sqlite3"
        self.connection = sqlite3.connect(str(self.database_path))
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute(INDEX_SCHEMA)
        self.connection.execute(GROUP_SCHEMA)
        self.connection.execute(MEMBER_SCHEMA)
        self.connection.execute(LINE_SCHEMA)
        self.connection.commit()
        fd = os.open(self.index_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self.journal = os.fdopen(fd, "a", encoding="utf-8")
        self.count = 0

    def add(self, key: str, body: str, line: int | None = None) -> str:
        """Archive and index one block; returns its sha256."""
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        self.journal.write(json.dumps({"key": key, "sha256": digest, "chars": len(body)}) + "\n")
        self.journal.flush()
        os.fsync(self.journal.fileno())
        self.connection.execute(
            "INSERT INTO elided(key, sha256, chars, body) VALUES (?, ?, ?, ?)",
            (key, digest, len(body), body),
        )
        if line is not None:
            self.connection.execute(
                "INSERT OR REPLACE INTO elided_lines(key, line) VALUES (?, ?)", (key, int(line))
            )
        self.connection.commit()
        self.count += 1
        return digest

    def search(self, query: str, limit: int = 10) -> list[str]:
        rows = self.connection.execute(
            "SELECT key FROM elided WHERE elided MATCH ? LIMIT ?", (query, limit)
        ).fetchall()
        return [row[0] for row in rows]

    def add_group(self, group: dict) -> None:
        """Record one pointer group and its members, committed before use.

        The group row carries the summary; the member rows carry the individual
        pointers it stands for.  A group stub whose ``gid`` is not here, or whose
        member count disagrees, is refused by ``verify_groups`` -- a group stub is
        a promise that the index it names can expand it.
        """
        self.connection.execute(
            "INSERT OR REPLACE INTO pointer_groups"
            "(gid, label, project, summary, chars, blocks, first_line, last_line)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                group["gid"],
                group.get("label", ""),
                group.get("project", ""),
                group.get("summary", ""),
                int(group.get("chars") or 0),
                int(group.get("blocks") or len(group.get("members") or [])),
                int(group.get("first_line") or 0),
                int(group.get("last_line") or 0),
            ),
        )
        for member in group.get("members") or []:
            self.connection.execute(
                "INSERT OR REPLACE INTO pointer_group_members"
                "(gid, key, line, uuid, chars) VALUES (?, ?, ?, ?, ?)",
                (
                    group["gid"],
                    member["key"],
                    int(member.get("line") or 0),
                    member.get("uuid"),
                    int(member.get("chars") or 0),
                ),
            )
        self.connection.commit()

    def group_members(self, gid: str) -> list[dict]:
        rows = self.connection.execute(
            "SELECT key, line, uuid, chars FROM pointer_group_members"
            " WHERE gid = ? ORDER BY line",
            (gid,),
        ).fetchall()
        return [
            {"key": row[0], "line": row[1], "uuid": row[2], "chars": row[3]} for row in rows
        ]

    def body(self, key: str) -> str | None:
        row = self.connection.execute("SELECT body FROM elided WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def has_group(self, gid: str) -> bool:
        row = self.connection.execute(
            "SELECT 1 FROM pointer_groups WHERE gid = ?", (gid,)
        ).fetchone()
        return row is not None

    def close(self) -> None:
        try:
            self.connection.close()
        finally:
            try:
                self.journal.close()
            except OSError:
                pass


# --------------------------------------------------------------------------
# harness accounting: what a cold reload pays before the conversation
# --------------------------------------------------------------------------


class HarnessScopeError(ValueError):
    """The harness resolver was given an ambiguous scope (two files, or none)."""


@dataclass
class HarnessBaseline:
    """What one cold reload pays before it reads a single conversation token."""

    family: str
    scope: str
    tokens: int
    chars: int
    index_tokens: int = 0
    source: str = "measured"
    files: list = field(default_factory=list)

    def as_report(self) -> dict:
        return {
            "harness_family": self.family,
            "harness_scope": self.scope,
            "harness_tokens": int(self.tokens),
            "harness_chars": int(self.chars),
            "harness_index_tokens": int(self.index_tokens),
            "harness_source": self.source,
            "harness_files": [dict(item) for item in self.files],
        }


def _normalised(value: object) -> str:
    return str(value or "").strip().lower()


def _first_existing(paths: list[Path]) -> Path | None:
    for path in paths:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _harness_estimate(
    family: str,
    scope: str,
    index_tokens: int,
    reason: str,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> HarnessBaseline:
    """The documented fallback, labelled with WHY it had to be used."""
    return HarnessBaseline(
        family=family,
        scope=scope,
        tokens=DEFAULT_HARNESS_ESTIMATE_TOKENS + int(index_tokens),
        chars=int(DEFAULT_HARNESS_ESTIMATE_TOKENS * float(chars_per_token)),
        index_tokens=int(index_tokens),
        source=reason,
        files=[],
    )


def _harness_paths(
    family: str,
    scope: str,
    home: Path | None = None,
    scope_files: list[Path] | None = None,
) -> tuple[Path | None, Path] | None:
    """Name the two files a seat loads, or None when the pair is unnameable."""
    family, scope = _normalised(family), _normalised(scope)
    if family not in HARNESS_FAMILY_FILENAME or scope not in HARNESS_SCOPE_DIRECTORY:
        return None
    home = Path(home).expanduser() if home is not None else Path.home()
    filename = HARNESS_FAMILY_FILENAME[family]
    if scope_files is not None:
        supplied = [Path(item).expanduser() for item in scope_files]
        if len(supplied) != 1:
            raise HarnessScopeError(
                "harness-scope-ambiguous: {} scope files supplied ({}); a seat "
                "loads exactly one".format(
                    len(supplied), ", ".join(str(item) for item in supplied) or "none"
                )
            )
        scope_path = supplied[0]
    else:
        scope_path = home / HARNESS_SCOPE_DIRECTORY[scope] / filename
    global_path = _first_existing(
        [home / ".claude" / filename, home / filename, home / ".claude" / "CLAUDE.md"]
    )
    return global_path, scope_path


def resolve_harness(
    family: str,
    scope: str,
    *,
    home: Path | None = None,
    scope_files: list[Path] | None = None,
    index_tokens: int = 0,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
) -> HarnessBaseline:
    """Measure ONE global instruction file plus exactly ONE scope file.

    ``family`` is the agent family (``claude`` reads CLAUDE.md, Codex-style
    agents read AGENTS.md); ``scope`` is ``helmcortex`` or ``dotcortex``.  The
    two names are never summed, and the two scopes are never summed: doing
    either doubles the harness and starves the conversation.  A caller that
    supplies two scope files is refused loudly instead of quietly counting both.
    Hermes is excluded -- it carries its own harness and is not a normal seat --
    so its baseline is zero and the report says ``excluded:hermes``.
    """
    family, scope = _normalised(family), _normalised(scope)
    index_tokens = max(0, int(index_tokens))
    if family in HARNESS_EXCLUDED_FAMILIES:
        return HarnessBaseline(family, scope, 0, 0, index_tokens, "excluded:hermes", [])
    paths = _harness_paths(family, scope, home, scope_files)
    if paths is None:
        reason = (
            "estimate:family-unknown"
            if family not in HARNESS_FAMILY_FILENAME
            else "estimate:scope-unknown"
        )
        return _harness_estimate(family, scope, index_tokens, reason, chars_per_token)
    global_path, scope_path = paths
    if global_path is None or not scope_path.is_file():
        return _harness_estimate(
            family, scope, index_tokens, "estimate:measurement-failed", chars_per_token
        )
    files: list[dict] = []
    chars = 0
    for role, path in (("global", global_path), ("scope", scope_path)):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return _harness_estimate(
                family, scope, index_tokens, "estimate:measurement-failed", chars_per_token
            )
        files.append({"role": role, "path": str(path), "chars": len(text)})
        chars += len(text)
    return HarnessBaseline(
        family=family,
        scope=scope,
        tokens=estimate_tokens(chars, chars_per_token) + index_tokens,
        chars=chars,
        index_tokens=index_tokens,
        source="measured",
        files=files,
    )


def harness_signature(
    paths: list[Path], family: str, scope: str, index_tokens: int = 0
) -> str:
    """Cheap identity of the counted files: a cache hit then needs no read."""
    material = [_normalised(family), _normalised(scope), str(int(index_tokens))]
    for path in paths:
        try:
            stat = path.stat()
            material.append("{}:{}:{}".format(path, stat.st_size, stat.st_mtime_ns))
        except OSError:
            material.append("{}:missing".format(path))
    return hashlib.sha256("\n".join(material).encode("utf-8")).hexdigest()


def _read_harness_cache(cache_path: Path, seat: str | None, signature: str) -> HarnessBaseline | None:
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != HARNESS_SCHEMA:
        return None
    if payload.get("signature") != signature or payload.get("seat") != seat:
        return None
    report = payload.get("baseline")
    if not isinstance(report, dict):
        return None
    tokens = report.get("harness_tokens")
    if isinstance(tokens, bool) or not isinstance(tokens, int):
        return None
    files = report.get("harness_files")
    return HarnessBaseline(
        family=str(report.get("harness_family") or ""),
        scope=str(report.get("harness_scope") or ""),
        tokens=tokens,
        chars=int(report.get("harness_chars") or 0),
        index_tokens=int(report.get("harness_index_tokens") or 0),
        source="cache",
        files=[item for item in files if isinstance(item, dict)] if isinstance(files, list) else [],
    )


def _write_harness_cache(
    cache_path: Path, seat: str | None, signature: str, baseline: HarnessBaseline
) -> None:
    payload = {
        "schema": HARNESS_SCHEMA,
        "seat": seat,
        "signature": signature,
        "measured_at": int(time.time()),
        "baseline": baseline.as_report(),
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache_path.with_name(cache_path.name + ".tmp")
        temporary.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
        os.replace(temporary, cache_path)
    except OSError:
        # A cache that cannot be written is a slow path, never a failed pass.
        pass


def measure_harness(
    family: str,
    scope: str,
    *,
    home: Path | None = None,
    scope_files: list[Path] | None = None,
    index_tokens: int = 0,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    cache_path: Path | None = None,
    seat: str | None = None,
    override_tokens: int = 0,
    refresh: bool = False,
) -> HarnessBaseline:
    """Measure the harness once, cache it per seat, and label where it came from.

    ``override_tokens`` (CLAUDE_IDLE_COMPACT_HARNESS_TOKENS) wins outright and is
    reported as ``override``.  The cache is keyed by seat AND by the (path, size,
    mtime) signature of the two counted files, so a changed instruction file
    re-measures and an unchanged one costs two stats.  Everything that cannot be
    measured falls back to the documented estimate with the reason in ``source``.
    """
    family, scope = _normalised(family), _normalised(scope)
    if int(override_tokens or 0) > 0:
        return HarnessBaseline(
            family=family,
            scope=scope,
            tokens=int(override_tokens),
            chars=int(int(override_tokens) * float(chars_per_token)),
            index_tokens=0,
            source="override",
            files=[],
        )
    index_tokens = max(0, int(index_tokens))
    paths = _harness_paths(family, scope, home, scope_files)
    signature = None
    if paths is not None:
        signature = harness_signature(
            [path for path in paths if path is not None], family, scope, index_tokens
        )
    if cache_path is not None and signature is not None and not refresh:
        cached = _read_harness_cache(Path(cache_path), seat, signature)
        if cached is not None:
            return cached
    baseline = resolve_harness(
        family,
        scope,
        home=home,
        scope_files=scope_files,
        index_tokens=index_tokens,
        chars_per_token=chars_per_token,
    )
    if cache_path is not None and signature is not None and baseline.source == "measured":
        _write_harness_cache(Path(cache_path), seat, signature, baseline)
    return baseline


# --------------------------------------------------------------------------
# relevance selection (Decider: Honey first, Kikin second)
# --------------------------------------------------------------------------


def _live_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value.startswith(("http://", "https://")):
        return None
    if "YOUR_" in value:
        return None
    return value


def _post_json(url: str, payload: dict, timeout_ms: int) -> tuple[dict | None, str]:
    """One bounded POST.  Returns (decoded, status); never raises."""
    import socket
    import urllib.error
    import urllib.request

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "DotCortex-claude-warm/offline-compact",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(0.05, timeout_ms / 1000.0)) as response:
            raw = response.read(8 * 1024 * 1024)
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            return None, "invalid"
        return decoded, "ok"
    except (socket.timeout, TimeoutError):
        # socket.timeout is an OSError subclass: name it first so a slow
        # endpoint is never mislabelled as unavailable.
        return None, "timeout"
    except (urllib.error.HTTPError, urllib.error.URLError, ConnectionError, OSError):
        return None, "unavailable"
    except (TypeError, ValueError):
        return None, "invalid"


def _r2d2d_scores(decoded: dict, ids: list[str]) -> dict[str, float] | None:
    answers = decoded.get("answers")
    if not isinstance(answers, list) or len(answers) != len(ids):
        return None
    scores: dict[str, float] = {}
    for key, answer in zip(ids, answers):
        p_yes = answer.get("p_yes") if isinstance(answer, dict) else None
        if isinstance(p_yes, bool) or not isinstance(p_yes, (int, float)):
            return None
        p_yes = float(p_yes)
        if not math.isfinite(p_yes) or p_yes < 0.0 or p_yes > 1.0:
            return None
        scores[key] = p_yes
    return scores


def _kikin_scores(decoded: dict, ids: list[str]) -> dict[str, float] | None:
    answers = decoded.get("answers")
    if not isinstance(answers, dict):
        return None
    scores: dict[str, float] = {}
    for index, key in enumerate(ids):
        answer = answers.get("q{}".format(index))
        value = answer.get("noul") if isinstance(answer, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        value = float(value)
        if not math.isfinite(value) or value < 0.0 or value > 1.0:
            return None
        scores[key] = value
    return scores


class DeciderRanker:
    """Ask the System One Decider which elidable items to keep verbatim.

    Honey (r2d2d ``/decide``) is asked first; Kikin (``/v1/systemone``) second,
    each with the REMAINING budget (never the full budget twice).  One question
    per candidate rides a single request per endpoint.  Every failure mode is
    "no ranking": the deterministic recency fallback then runs and the report
    says so.
    """

    def __init__(
        self,
        honey_url: str | None = None,
        kikin_url: str | None = None,
        budget_ms: int = DEFAULT_DECIDER_BUDGET_MS,
        max_questions: int = DEFAULT_DECIDER_MAX_QUESTIONS,
        excerpt_chars: int = DEFAULT_DECIDER_EXCERPT_CHARS,
    ):
        self.honey_url = _live_url(honey_url)
        self.kikin_url = _live_url(kikin_url)
        self.budget_ms = max(200, int(budget_ms))
        self.max_questions = max(1, int(max_questions))
        self.excerpt_chars = max(80, int(excerpt_chars))

    @classmethod
    def from_env(cls, env: dict | None = None) -> "DeciderRanker | None":
        values: dict = dict(os.environ) if env is None else dict(env)
        if str(values.get("CLAUDE_IDLE_COMPACT_DECIDER", "auto")).strip().lower() == "off":
            return None
        honey = values.get("CLAUDE_IDLE_COMPACT_HONEY_DECIDER_URL") or values.get(
            "SO_APPROVAL_HONEY_DECIDER_URL"
        )
        kikin = (
            values.get("CLAUDE_IDLE_COMPACT_KIKIN_DECIDER_URL")
            or values.get("SO_APPROVAL_KIKIN_DECIDER_URL")
            or KIKIN_PLACEHOLDER_URL
        )
        try:
            budget_ms = int(
                values.get("CLAUDE_IDLE_COMPACT_DECIDER_BUDGET_MS", DEFAULT_DECIDER_BUDGET_MS)
            )
        except (TypeError, ValueError):
            budget_ms = DEFAULT_DECIDER_BUDGET_MS
        try:
            max_questions = int(
                values.get("CLAUDE_IDLE_COMPACT_DECIDER_MAX_QUESTIONS", DEFAULT_DECIDER_MAX_QUESTIONS)
            )
        except (TypeError, ValueError):
            max_questions = DEFAULT_DECIDER_MAX_QUESTIONS
        ranker = cls(honey, kikin, budget_ms=budget_ms, max_questions=max_questions)
        if not ranker.honey_url and not ranker.kikin_url:
            return None
        return ranker

    def rank(self, candidates: list[Candidate]) -> RankOutcome:
        import time as _time

        outcome = RankOutcome()
        if not candidates:
            outcome.selector = "fallback:no-candidates"
            outcome.status = "empty"
            return outcome
        # Ask about the largest blocks: they are what the ceiling depends on.
        ordered = sorted(candidates, key=lambda c: (-c.chars, c.position))[: self.max_questions]
        ids = [c.key for c in ordered]
        by_key = {c.key: c for c in ordered}
        state = {
            "task": "claude-warm offline compaction",
            "items": [
                {"id": key, "chars": by_key[key].chars, "excerpt": by_key[key].excerpt}
                for key in ids
            ],
        }
        questions_text = [
            {"question": "{} (item {})".format(DECIDER_KEEP_QUESTION, key), "type": "noul"}
            for key in ids
        ]
        started = _time.monotonic()
        deadline = started + self.budget_ms / 1000.0

        # Honey first (r2d2d shape: one shared state, questions list, p_yes).
        if self.honey_url:
            remaining = int((deadline - _time.monotonic()) * 1000)
            if remaining >= 200:
                payload = {"state": json.dumps(state), "questions": questions_text}
                decoded, status = _post_json(self.honey_url, payload, remaining)
                outcome.status = status
                outcome.endpoint = "honey"
                if decoded is not None:
                    scores = _r2d2d_scores(decoded, ids)
                    if scores is not None:
                        outcome.scores = scores
                        outcome.selector = "decider:honey"
                        outcome.status = "ok"
                        outcome.answered = len(scores)
                        outcome.latency_ms = int((_time.monotonic() - started) * 1000)
                        return outcome
                    outcome.status = "invalid"
                if outcome.status == "timeout":
                    outcome.latency_ms = int((_time.monotonic() - started) * 1000)
                    outcome.selector = "fallback:decider-timeout"
                    return outcome
            else:
                outcome.status = "timeout"

        # Kikin second, with only what is left of the one shared budget.
        if self.kikin_url:
            remaining = int((deadline - _time.monotonic()) * 1000)
            if remaining >= 200:
                payload = {
                    "questions": {
                        "q{}".format(index): {
                            "type": "noul",
                            "instructions": "Judge one transcript item for compaction.",
                            "criteria": {"keep": DECIDER_KEEP_QUESTION},
                            "evidence_ids": [key],
                        }
                        for index, key in enumerate(ids)
                    },
                    "state": state,
                    "limits": {"deadline_ms": remaining},
                }
                decoded, status = _post_json(self.kikin_url, payload, remaining)
                outcome.status = status
                outcome.endpoint = "kikin"
                if decoded is not None:
                    scores = _kikin_scores(decoded, ids)
                    if scores is not None:
                        outcome.scores = scores
                        outcome.selector = "decider:kikin"
                        outcome.status = "ok"
                        outcome.answered = len(scores)
                        outcome.latency_ms = int((_time.monotonic() - started) * 1000)
                        return outcome
                    outcome.status = "invalid"

        outcome.latency_ms = int((_time.monotonic() - started) * 1000)
        outcome.selector = "fallback:decider-{}".format(outcome.status or "unavailable")
        return outcome


# --------------------------------------------------------------------------
# candidate selection and the ceiling
# --------------------------------------------------------------------------


def elidable_candidates(
    records: list[dict],
    keep_recent_records: int,
    stub_over_chars: int,
    excerpt_chars: int = DEFAULT_DECIDER_EXCERPT_CHARS,
    include_prose: bool = False,
) -> list[Candidate]:
    boundary = max(0, len(records) - max(0, keep_recent_records))
    found: list[Candidate] = []
    for position, record in enumerate(records[:boundary]):
        if not is_context_record(record):
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            # A record whose whole content is one string: Claude Code writes the
            # native compaction summary ("This session is being continued...")
            # and every channel message this way. block_index -1 names it.
            if include_prose and len(content) > stub_over_chars:
                found.append(
                    Candidate(
                        key="r{}-s".format(position),
                        position=position,
                        block_index=-1,
                        chars=len(content),
                        uuid=record.get("uuid") if isinstance(record.get("uuid"), str) else None,
                        excerpt="\n".join(content.splitlines()[:6])[:excerpt_chars],
                    )
                )
            continue
        if not isinstance(content, list):
            continue
        for block_index, part in enumerate(content):
            kinds = ("tool_result",) + (PROSE_BLOCK_TYPES if include_prose else ())
            if not isinstance(part, dict) or part.get("type") not in kinds:
                continue
            text = block_text(part)
            if len(text) <= stub_over_chars:
                continue
            excerpt = "\n".join(text.splitlines()[:6])[:excerpt_chars]
            found.append(
                Candidate(
                    key="r{}-{}".format(position, block_index),
                    position=position,
                    block_index=block_index,
                    chars=len(text),
                    uuid=record.get("uuid") if isinstance(record.get("uuid"), str) else None,
                    excerpt=excerpt,
                )
            )
    return found


def drop_order(candidates: list[Candidate], scores: dict[str, float] | None) -> list[Candidate]:
    """Lowest relevance first; unscored items sit at neutral 0.5.

    Neutral is deliberate: an item the Decider never judged is neither proof of
    relevance nor proof of irrelevance, so it is dropped after genuinely
    low-relevance items and before genuinely high-relevance ones.  Within a
    score band the oldest and largest go first, which is the deterministic
    fallback order when no selector answered at all.
    """
    scores = scores or {}
    return sorted(
        candidates,
        key=lambda c: (scores.get(c.key, 0.5), c.position, -c.chars),
    )


def pointer_text(chars: int, line: int, name: str) -> str:
    """The replacement for an elided block: a POINTER into the full transcript.

    Ruling R-0032: an elided block is not deleted, it is moved out of the working
    context and pointed at.  The pointer names the source file, the 1-based JSONL
    line of that record and the original character count, so the agent can read
    the full text back or query the FTS index for it.  The source transcript is
    never deleted, so every pointer resolves.
    """
    return POINTER_TEMPLATE.format(chars=int(chars), line=int(line), name=name)


POINTER_LINE_RE = re.compile(r"at line ([\d,]+) of ")


def pointer_line(text: object) -> int | None:
    """The line number a pointer stub CLAIMS, or None when it names none.

    Verification reads this number out of the text it actually wrote, never from
    the bookkeeping around it: a pointer whose printed line disagrees with the
    record it came from must be caught, and only the text is what the agent sees.
    """
    match = POINTER_LINE_RE.search(str(text))
    if not match:
        return None
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return None


def stub_length_bound(candidate: Candidate, name: str = "source.jsonl", line: int = 10**9) -> int:
    """Upper bound on a pointer's length for this candidate.

    ``line`` defaults to a nine-digit number so the bound never under-counts when
    the real line is shorter than the bound assumes; the ceiling arithmetic below
    therefore always errs toward eliding one more block, never toward breaching
    the ceiling.
    """
    return len(pointer_text(candidate.chars, line, name))


def choose_elisions(
    candidates: list[Candidate],
    chars_before: int,
    ceiling_tokens: int,
    chars_per_token: float,
    scores: dict[str, float] | None,
    *,
    pointer_name: str = "source.jsonl",
    max_line: int = 10**9,
) -> tuple[list[Candidate], int]:
    """Elide lowest-relevance candidates until the ceiling is met.

    Returns (chosen, chars_after).  ``ceiling_tokens`` is the CONVERSATION budget
    (the cold-reload ceiling minus the measured harness), and comparison happens
    in characters -- the unit actually measured -- so rounding never hides a
    breach of the ceiling.
    """
    ceiling_chars = ceiling_tokens * chars_per_token
    remaining = chars_before
    chosen: list[Candidate] = []
    if remaining <= ceiling_chars:
        return chosen, remaining
    for candidate in drop_order(candidates, scores):
        if remaining <= ceiling_chars:
            break
        saving = candidate.chars - stub_length_bound(candidate, pointer_name, max_line)
        if saving <= 0:
            continue
        chosen.append(candidate)
        remaining -= saving
    return chosen, remaining


def verify_pointers(path: Path, pointers: list[dict]) -> list[dict]:
    """Re-read every pointer's line and confirm it names the record it claims.

    A pointer is a promise about a line in a file on disk.  This walks the file
    once, and for each promised line parses the record and checks the uuid (and
    the block's original character count) against what the pointer asserts.  Any
    discrepancy -- wrong line, moved record, unparseable line, missing line -- is
    returned as a mismatch, and the caller refuses to ship the output.
    """
    wanted: dict[int, list[dict]] = {}
    for pointer in pointers:
        wanted.setdefault(int(pointer["line"]), []).append(pointer)
    mismatches: list[dict] = []
    seen: set[int] = set()
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            for number, raw in enumerate(handle, start=1):
                promised = wanted.get(number)
                if not promised:
                    continue
                seen.add(number)
                try:
                    record = json.loads(raw)
                except ValueError:
                    mismatches.append({"line": number, "reason": "unparseable"})
                    continue
                if not isinstance(record, dict):
                    mismatches.append({"line": number, "reason": "not-a-record"})
                    continue
                for pointer in promised:
                    if not pointer.get("names_line", True):
                        mismatches.append(
                            {"line": number, "key": pointer.get("key"), "reason": "no-line-number"}
                        )
                        continue
                    expected_uuid = pointer.get("uuid")
                    if expected_uuid is not None and record.get("uuid") != expected_uuid:
                        mismatches.append(
                            {
                                "line": number,
                                "key": pointer.get("key"),
                                "reason": "uuid-mismatch",
                                "expected": expected_uuid,
                                "found": record.get("uuid"),
                            }
                        )
                        continue
                    block_index = pointer.get("block_index")
                    message = record.get("message")
                    content = message.get("content") if isinstance(message, dict) else None
                    if block_index == -1 and isinstance(content, str):
                        # A whole-string record: measure the string itself.
                        if len(content) != int(pointer.get("chars", -1)):
                            mismatches.append(
                                {
                                    "line": number,
                                    "key": pointer.get("key"),
                                    "reason": "char-count-mismatch",
                                    "expected": int(pointer.get("chars", -1)),
                                    "found": len(content),
                                }
                            )
                        continue
                    if (
                        not isinstance(content, list)
                        or not isinstance(block_index, int)
                        or block_index >= len(content)
                        or not isinstance(content[block_index], dict)
                    ):
                        mismatches.append(
                            {"line": number, "key": pointer.get("key"), "reason": "block-missing"}
                        )
                        continue
                    # Measure the same text the compactor folded: a prose
                    # block's text and a tool call's arguments are not in
                    # ``content``, and counting them as zero would flag every
                    # honest prose pointer as a lie.
                    found_chars = len(block_text(content[block_index]))
                    if found_chars != int(pointer.get("chars", -1)):
                        mismatches.append(
                            {
                                "line": number,
                                "key": pointer.get("key"),
                                "reason": "char-count-mismatch",
                                "expected": int(pointer.get("chars", -1)),
                                "found": found_chars,
                            }
                        )
    except OSError:
        mismatches.append({"line": None, "reason": "source-unreadable"})
    for number in sorted(set(wanted) - seen):
        for pointer in wanted[number]:
            mismatches.append(
                {"line": number, "key": pointer.get("key"), "reason": "line-missing"}
            )
    return mismatches


def _stub_text(candidate: Candidate, text: str, line: int, name: str) -> str:
    return pointer_text(len(text), line, name)


# --------------------------------------------------------------------------
# pointers to indexes of pointers: grouped stubs, summarised by task
# --------------------------------------------------------------------------
#
# One stub per elided block costs about 100 characters each, and a long session
# elides thousands of blocks: the stubs themselves become a payload.  So a run of
# elisions that belongs to ONE task can be replaced by a single stub that points
# at a group in the index, which in turn lists the individual pointers.  Two
# rules make that safe and useful:
#
#   * a group stub is only used when it is genuinely cheaper than the individual
#     stubs it replaces (otherwise the finer pointer is strictly better);
#   * a group stub MUST carry a summary of what the group covers, by task and
#     project -- a bare group id is refused, because a pointer nobody can read is
#     worse than the text it replaced.

POINTER_GROUP_MAX_LABEL_CHARS = 88
POINTER_GROUP_MAX_SUMMARY_CHARS = 360
POINTER_GROUP_MIN_MEMBERS = 3
POINTER_GROUP_MIN_SAVING_CHARS = 400
POINTER_GROUP_TEMPLATE = (
    "[elided {count} blocks, {chars:,} chars \u2014 {label} \u2014 at line {line:,} of {name} "
    "through line {last:,}; group {gid} of {index}; {summary}]"
)
POINTER_GROUP_MEMBER_TEMPLATE = "[{gid} member: {chars:,} chars at line {line:,} of {name}]"
POINTER_GROUP_RE = re.compile(r"; group (g[\w-]+) of ")


SYNTHETIC_TURN_MARKERS = (
    "this session is being continued",
    "my reply to",
    "caveat: the messages below",
    "context compacted",
    "tool loaded",
    "stop hook feedback",
    "hook feedback",
    "system:",
    "base directory for this skill",
    "skill loaded",
    "working directory:",
)
# A task label must be long enough to name work.  Short interjections ("Yes",
# "Do it") answer the current task rather than starting a new one, so they keep
# the label they inherited instead of splitting a group in two.
TASK_LABEL_MIN_CHARS = 16


def _task_instruction(record: dict, max_chars: int) -> str:
    """The operator's instruction in this record, or "" when it is not one.

    A task label must be something a human said: continuation summaries, tool
    echoes and harness notes all arrive as ``user`` records, and labelling a
    group "This session is being continued..." would describe the bookkeeping
    instead of the work.
    """
    if record.get("isCompactSummary") or record.get("type") == "summary":
        return ""
    message = record.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return ""
    text = human_text(record).strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered.startswith(SYNTHETIC_TURN_MARKERS):
        return ""
    first = " ".join(text.splitlines()[0].split())
    if not first or first.startswith(("<", "[", "Caveat:")):
        return ""
    if first.endswith(":"):
        return ""
    if "/.claude/" in first or "/skills/" in first:
        return ""
    return first[:max_chars]


def task_labels(records: list[dict], max_chars: int = POINTER_GROUP_MAX_LABEL_CHARS) -> list[str]:
    """Label every record with the task it belongs to.

    A task starts at a human turn: the operator's own words are what define a
    unit of work, so the label is the first line of the most recent human message.
    Records before the first human turn carry no label, and their elisions stay
    ungrouped rather than being filed under a task nobody stated.
    """
    labels: list[str] = []
    current = ""
    for record in records:
        instruction = _task_instruction(record, max_chars)
        if instruction:
            # A short reply ("Yes", "Do it") answers the task it inherited; it
            # only becomes a label when there is nothing else to name.
            if len(instruction) >= TASK_LABEL_MIN_CHARS or not current:
                current = instruction
        labels.append(current)
    return labels


def _group_summary(count: int, chars: int, members: list[Candidate], texts: dict[str, str]) -> str:
    """A deterministic summary of what a group contains: no model, no guessing.

    What a reader needs from a summary is what the blocks WERE: which files they
    touched.  That is read off the text itself, so the summary cannot drift from
    the content it describes.  Round 9 (Telegram 11253): the summary carries NO
    per-block preview text -- no verbatim first lines of member blocks.  The
    index is the store and keeps the full block bodies byte-exact; the pointer
    stub that travels in the transcript stays minimal (counts and file paths
    only), so no block content rides in a pointer.
    """
    paths: list[str] = []
    for candidate in members:
        for match in re.findall(r"(?:/[\w.+-]+){2,}", texts.get(candidate.key, "")[:2000]):
            if match not in paths:
                paths.append(match)
        if len(paths) >= 4:
            break
    parts = ["{} blocks, {:,} chars".format(count, chars)]
    if paths:
        parts.append("files: " + ", ".join(paths[:4]))
    summary = "; ".join(parts)
    return summary[:POINTER_GROUP_MAX_SUMMARY_CHARS]


def build_pointer_groups(
    rows: list[tuple[int, dict]],
    chosen: list[Candidate],
    *,
    texts: dict[str, str],
    project: str = "",
    pointer_name: str = "source.jsonl",
    min_members: int = POINTER_GROUP_MIN_MEMBERS,
    min_saving_chars: int = POINTER_GROUP_MIN_SAVING_CHARS,
) -> tuple[list[dict], dict[str, tuple[str, str]]]:
    """Group elisions by task; collapse only the groups where that saves space.

    Returns (groups, plan).  ``plan`` maps a candidate key to ``(gid, role)``
    where role is ``"head"`` (the stub that carries the group's summary) or
    ``"member"``.  Candidates absent from ``plan`` keep their individual pointer,
    so a group that would cost more than it saves never appears.
    """
    labels = task_labels([record for _number, record in rows])
    number_by_position = {position: number for position, (number, _record) in enumerate(rows)}
    # A pointer must name the line in the file on disk, which is the row's own
    # number, never an index we recomputed from arithmetic.
    line_of: dict[str, int] = {
        candidate.key: int(number_by_position.get(candidate.position, 0)) for candidate in chosen
    }

    buckets: dict[str, list[Candidate]] = {}
    for candidate in chosen:
        label = labels[candidate.position] if candidate.position < len(labels) else ""
        buckets.setdefault(label, []).append(candidate)

    groups: list[dict] = []
    plan: dict[str, tuple[str, str]] = {}
    for label, members in buckets.items():
        if len(members) < max(2, int(min_members)):
            continue
        members = sorted(members, key=lambda c: (line_of.get(c.key, 0), c.block_index))
        chars = sum(candidate.chars for candidate in members)
        summary = _group_summary(len(members), chars, members, texts)
        if not summary or not summary.strip():
            # No summary, no group: a group stub must say what it covers.
            continue
        gid = "g{:02d}".format(len(groups) + 1)
        first_line = line_of.get(members[0].key, 0)
        last_line = line_of.get(members[-1].key, 0)
        head = POINTER_GROUP_TEMPLATE.format(
            count=len(members),
            chars=chars,
            label=label or "unlabelled task",
            line=first_line,
            name=pointer_name,
            last=last_line,
            gid=gid,
            index="index",
            summary=summary,
        )
        collapsed_cost = len(head) + sum(
            len(
                POINTER_GROUP_MEMBER_TEMPLATE.format(
                    gid=gid, chars=candidate.chars, line=line_of.get(candidate.key, 0), name=pointer_name
                )
            )
            for candidate in members[1:]
        )
        individual_cost = sum(
            len(pointer_text(candidate.chars, line_of.get(candidate.key, 0), pointer_name))
            for candidate in members
        )
        if individual_cost - collapsed_cost < int(min_saving_chars):
            continue
        group = {
            "gid": gid,
            "label": label,
            "project": project,
            "summary": summary,
            "chars": chars,
            "blocks": len(members),
            "first_line": first_line,
            "last_line": last_line,
            "members": [
                {
                    "key": candidate.key,
                    "line": line_of.get(candidate.key, 0),
                    "uuid": candidate.uuid,
                    "chars": candidate.chars,
                }
                for candidate in members
            ],
            "stub": head,
            "individual_cost": individual_cost,
            "collapsed_cost": collapsed_cost,
        }
        groups.append(group)
        plan[members[0].key] = (gid, "head")
        for candidate in members[1:]:
            plan[candidate.key] = (gid, "member")
    return groups, plan


def group_stub_for(gid: str, group: dict, member: Candidate, line: int, name: str) -> str:
    """The text written into an elided block that belongs to a collapsed group."""
    if group.get("stub") and group["members"] and group["members"][0]["key"] == member.key:
        return str(group["stub"])
    return POINTER_GROUP_MEMBER_TEMPLATE.format(gid=gid, chars=member.chars, line=line, name=name)


def group_id_in(text: str) -> str | None:
    """The group a stub CLAIMS, read out of the text itself."""
    match = POINTER_GROUP_RE.search(str(text))
    return match.group(1) if match else None


def verify_groups(index: "ElisionIndex", groups: list[dict]) -> list[dict]:
    """Every group stub must be expandable: the row exists and lists its members.

    A group stub is a promise that "group gNN of the index" can be opened.  If the
    group row is missing, or its member list is not exactly the set of blocks the
    stub swallowed, the promise is a lie and the pass must not ship.
    """
    mismatches: list[dict] = []
    for group in groups:
        gid = group["gid"]
        if not index.has_group(gid):
            mismatches.append({"gid": gid, "reason": "group-missing"})
            continue
        listed = {member["key"] for member in index.group_members(gid)}
        wanted = {member["key"] for member in group.get("members") or []}
        if listed != wanted:
            mismatches.append(
                {
                    "gid": gid,
                    "reason": "member-set-mismatch",
                    "missing": sorted(wanted - listed)[:5],
                    "extra": sorted(listed - wanted)[:5],
                }
            )
    return mismatches


# --------------------------------------------------------------------------
# round 8: the converging fold -- whole stretches become one range pointer
# --------------------------------------------------------------------------
#
# Per-block elision cannot always reach the ceiling: the stubs themselves, the
# prose kept verbatim and the un-elidable records hold the remainder.  So after
# the per-block pass, whole STRETCHES of older loader-visible records are folded
# into ONE range pointer each.  A range pointer is a single stub record naming
# the source line range, the block count, the human-message count and the group
# id in the index; every original block of the range is archived in the index
# first, so it stays retrievable byte-exact.  Stretches fold oldest first until
# the reload is under the ceiling; protected records split a range, and the
# recent tail is never folded -- it shrinks only step by step, down to a floor
# of RANGE_TAIL_FLOOR records.  A result that still exceeds the ceiling after
# that installs anyway (a large cut always installs) and alarms the operator.

RANGE_POINTER_TEMPLATE = (
    "[folded {records} records ({blocks} blocks, {humans} human messages), "
    "{chars:,} chars at line {first:,} of {name} through line {last:,}; "
    "group {gid} of {index}]"
)
RANGE_TAIL_FLOOR = 4


def prose_chars(record: dict) -> int:
    """Characters carried by prose blocks (text / tool_use) or whole-string content.

    With ``fold_prose`` off the per-block pass never folds prose, so a range
    must not swallow a record that carries any either: human words leave the
    working copy only as proven byte-exact relocations, never under a prose
    folding the operator turned off.
    """
    message = record.get("message")
    if not isinstance(message, dict):
        return 0
    content = message.get("content")
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(block_text(part))
            for part in content
            if isinstance(part, dict) and part.get("type") in PROSE_BLOCK_TYPES
        )
    return 0


def record_text_chars(record: dict) -> int:
    return all_text(record) + attachment_chars(record)


def visible_text_chars(records: list[dict], visible) -> int:
    return sum(record_text_chars(records[p]) for p in visible if p < len(records))


def foldable_positions(
    records: list[dict],
    *,
    visible,
    protected,
    pinned_summary,
    tail_start: int,
    fold_prose: bool,
) -> list[int]:
    """Positions a range fold may swallow, oldest first.

    Loader-visible only (a record the resume does not load saves nothing),
    never protected (preserved, anchor, dependencies -- a range splits around
    them), never the pinned summary, never inside the recent tail, and -- with
    prose folding off -- never a record that carries prose.  A record whose
    attachment payload would survive the fold still splits the range.  Every
    other record is INCLUDED even when it holds no message text at all (system
    bookkeeping, empty turns): letting a range step over such pass-through
    records merges what would otherwise be hundreds of one-record stretches,
    and each stretch costs one stub.
    """
    found: list[int] = []
    for position in sorted(visible):
        if position in protected or position == pinned_summary or position >= tail_start:
            continue
        if position >= len(records):
            continue
        record = records[position]
        if attachment_chars(record) > 0:
            continue
        # Round 10 (F4): a compact_boundary or a carried summary
        # (isCompactSummary) that still carries text is resume semantics, not
        # bulk -- it is never folded, wherever in the old history it sits.
        if _carries_resume_text(record):
            continue
        if not fold_prose and prose_chars(record) > 0:
            continue
        found.append(position)
    return found


def _carries_resume_text(record: dict) -> bool:
    """True for a compact_boundary / carried-summary record that still carries
    text: resume semantics, never bulk (round 10, F4).  Used both to keep such
    records out of the foldable set and as the hard barrier a range edge never
    moves across (round 11)."""
    if (
        record.get("subtype") == "compact_boundary"
        or record.get("type") == "compact_boundary"
        or record.get("isCompactSummary")
    ):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if (isinstance(content, str) and content) or (
            isinstance(content, list)
            and any(
                isinstance(part, dict) and (part.get("text") or text_of_part(part))
                for part in content
            )
        ):
            return True
    return False


def tool_use_positions(records: list[dict]) -> tuple[dict[str, int], dict[str, int]]:
    """tool_use_id -> position of the tool_use record and of its tool_result."""
    uses: dict[str, int] = {}
    results: dict[str, int] = {}
    for position, record in enumerate(records):
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and isinstance(part.get("id"), str):
                uses[part["id"]] = position
            elif part.get("type") == "tool_result" and isinstance(part.get("tool_use_id"), str):
                results[part["tool_use_id"]] = position
    return uses, results


def runs_keep_tool_pairs_whole(
    records: list[dict],
    runs: list[list[int]],
    *,
    pinned_summary: int | None = None,
) -> list[list[int]]:
    """Round 11 (R-0069): a tool_use and its tool_result are always folded
    into the SAME range.  When the pair would straddle a range edge, the edge
    MOVES -- every run between the two halves merges into one -- so the pair
    is never split (round 10 folded neither half, which is why a live session
    kept hundreds of unfolded tool blocks).  When one half is not foldable at
    all (recent tail, protected), NEITHER half folds: one side folded to a
    placeholder against a verbatim other side is a pair the resume cannot
    read.  A text-bearing compact_boundary / carried summary (or the pinned
    summary) between the halves is a HARD barrier (round 10, F4): the edge
    never moves across it, the pair drops instead.  Protected records stay
    out of the ranges: a merge never adds a non-foldable position to a run,
    so an intervening protected record keeps its content verbatim inside the
    span but is never archived or placeholdered.  Round 12 (Bunta T2): the
    drop CASCADES -- a record dropped because of one pair that also holds the
    other half of a second pair drops that pair too, so no pair is ever split
    (one half placeholdered against a verbatim other half)."""
    run_of: dict[int, int] = {}
    for index, run in enumerate(runs):
        for position in run:
            run_of[position] = index
    uses, results = tool_use_positions(records)
    barriers: set[int] = {
        position
        for position, record in enumerate(records)
        if _carries_resume_text(record)
    }
    if pinned_summary is not None:
        barriers.add(pinned_summary)
    parent = list(range(len(runs)))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    drop: set[int] = set()
    merged_any = False
    for tool_id, use_position in uses.items():
        result_position = results.get(tool_id)
        if result_position is None:
            continue
        use_run = run_of.get(use_position)
        result_run = run_of.get(result_position)
        if use_run is None or result_run is None:
            # one half is not foldable at all: never split the pair
            if use_run is not None:
                drop.add(use_position)
            if result_run is not None:
                drop.add(result_position)
            continue
        if use_run == result_run:
            continue
        low, high = min(use_position, result_position), max(use_position, result_position)
        if any(low < barrier < high for barrier in barriers):
            # resume semantics between the halves: the edge never moves
            # across it, so the pair is not folded at all
            drop.add(use_position)
            drop.add(result_position)
            continue
        # move the edge: merge every run from use_run to result_run into one
        merged_any = True
        root = find(use_run)
        for index in range(min(use_run, result_run), max(use_run, result_run) + 1):
            other = find(index)
            if other != root:
                low_root, high_root = min(root, other), max(root, other)
                parent[high_root] = low_root
                root = low_root
    # Round 12 (Bunta T2): the drop cascades to a fixpoint -- if exactly one
    # half of any pair is dropped, the other half drops too (a dropped record
    # may hold the other half of a second pair), so no pair is ever split.
    cascaded = True
    while cascaded:
        cascaded = False
        for tool_id, use_position in uses.items():
            result_position = results.get(tool_id)
            if result_position is None:
                continue
            if (use_position in drop) != (result_position in drop):
                drop.add(use_position)
                drop.add(result_position)
                cascaded = True
    if not drop and not merged_any:
        return runs
    groups: dict[int, list[int]] = {}
    for index, run in enumerate(runs):
        groups.setdefault(find(index), []).extend(run)
    merged: list[list[int]] = []
    for positions in groups.values():
        run = sorted(set(positions) - drop)
        if run:
            merged.append(run)
    merged.sort(key=lambda run: run[0])
    return merged


def contiguous_runs(ordered, foldable) -> list[list[int]]:
    """Maximal stretches of foldable positions IN RESUME ORDER.

    ``ordered`` is the loader-visible positions sorted; a stretch breaks at
    every visible record that may not be folded (protected, pinned, tail,
    attachment-bearing, prose with folding off).  Records the resume never
    loads (logging blobs interleaved between chain records) do NOT break a
    stretch: they carry nothing and the range simply steps over their lines.
    """
    foldable = set(foldable)
    runs: list[list[int]] = []
    current: list[int] = []
    for position in ordered:
        if position in foldable:
            current.append(position)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    return runs


def fold_range(
    index: "ElisionIndex",
    records: list[dict],
    rows: list[tuple[int, dict]],
    run: list[int],
    *,
    chosen_keys: dict,
    relocated_human: list[dict],
    pointers: list[dict],
    gid: str,
    pointer_name: str,
    project: str,
    label: str,
) -> tuple[dict, dict]:
    """Fold one stretch into one range pointer; returns (report row, group).

    Every block of every record in the range is archived in the index BEFORE
    the record loses it (the same ordering rule as the per-block pass).  The
    head record then carries the single range stub; the other records keep a
    NON-EMPTY placeholder OF THE SAME SHAPE (round 10, F1/R-0069: an emptied
    member breaks resume with API 400 "user messages must have non-empty
    content"), so the changed-key bookkeeping keeps its block indexes stable
    and every relocated human word stays provable.
    """
    placeholder = range_placeholder(gid)
    def processable(position: int) -> bool:
        """A member the fold actually rewrites: it has message text to archive."""
        record = records[position]
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return isinstance(content, (str, list)) and record_text_chars(record) > 0

    # The stub rides in the first member that has text; leading pass-through
    # records (no message text) are simply stepped over by the range's span.
    head = next((position for position in run if processable(position)), run[0])
    first_line = int(rows[head][0])
    last_line = int(rows[run[-1]][0])
    head_record = records[head]
    head_message = head_record.get("message")
    head_content = head_message.get("content") if isinstance(head_message, dict) else None
    head_was_list = isinstance(head_content, list)
    head_pointer = {"block_index": -1, "chars": 0, "uuid": head_record.get("uuid")}
    members: list[dict] = []
    texts: dict[str, str] = {}
    block_count = 0
    human_count = 0
    total_chars = 0
    for position in run:
        record = records[position]
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, (str, list)) or record_text_chars(record) <= 0:
            # pass-through member: nothing to archive, nothing to empty; the
            # range steps over it and it keeps the chain whole, untouched
            continue
        line_number = int(rows[position][0])
        uuid = record.get("uuid") if isinstance(record.get("uuid"), str) else None
        role = message.get("role") if isinstance(message, dict) else None
        if isinstance(content, str):
            key = "r{}-s".format(position)
            if key in chosen_keys:
                text = index.body(key) or ""
            else:
                text = content
                index.add(key, text, line_number)
                if role == "user":
                    relocated_human.append(
                        {
                            "key": key,
                            "hkey": "{}:-1".format(uuid),
                            "chars": len(text),
                            "kind": "text",
                            "text": text,
                        }
                    )
            members.append({"key": key, "line": line_number, "uuid": uuid, "chars": len(text)})
            texts[key] = text
            block_count += 1
            total_chars += len(text)
            if role == "user":
                human_count += 1
            if position == head:
                head_pointer = {"block_index": -1, "chars": len(text), "uuid": uuid}
            # keep the content SHAPE (str stays str, list stays list) so the
            # changed-key bookkeeping keeps its block indexes stable; the
            # placeholder is non-empty, so the record still resumes
            message["content"] = placeholder
        elif isinstance(content, list):
            for block_index, part in enumerate(content):
                key = "r{}-{}".format(position, block_index)
                if isinstance(part, dict):
                    if part.get("type") == "text" and isinstance(part.get("text"), str):
                        text = part["text"]
                    else:
                        # Round 10 (F3): every NON-TEXT block is archived WHOLE
                        # (sorted json.dumps) so it reads back byte-exact --
                        # block_text is lossy for tool_use (id/name) and
                        # tool_result (tool_use_id/is_error) blocks.
                        text = json.dumps(part, ensure_ascii=False, sort_keys=True)
                else:
                    text = json.dumps(part, ensure_ascii=False)
                if key in chosen_keys:
                    original = index.body(key)
                    if original is not None:
                        text = original
                else:
                    index.add(key, text, line_number)
                    if (
                        isinstance(part, dict)
                        and part.get("type") == "text"
                        and role == "user"
                    ):
                        relocated_human.append(
                            {
                                "key": key,
                                "hkey": "{}:{}".format(uuid, block_index),
                                "chars": len(block_text(part)),
                                "kind": "text",
                                "text": block_text(part),
                            }
                        )
                members.append({"key": key, "line": line_number, "uuid": uuid, "chars": len(text)})
                texts[key] = text
                block_count += 1
                total_chars += len(text)
                if position == head and head_pointer["block_index"] == -1 and isinstance(part, dict):
                    # the pointer names the first block of the head record;
                    # verification measures that block in the SOURCE file
                    head_pointer = {
                        "block_index": block_index,
                        "chars": len(block_text(part)) if key not in chosen_keys else len(text),
                        "uuid": uuid,
                    }
            if role == "user":
                human_count += 1
            # same shape, one non-empty placeholder per original block
            message["content"] = [placeholder_part(part, placeholder) for part in content]
    stub = RANGE_POINTER_TEMPLATE.format(
        records=len(run),
        blocks=block_count,
        humans=human_count,
        chars=total_chars,
        first=first_line,
        name=pointer_name,
        last=last_line,
        gid=gid,
        index="index",
    )
    if head_was_list:
        # Keep every block index stable: the range stub rides in the head's
        # first text part (or its first part), the other parts are emptied IN
        # PLACE, so the changed-key bookkeeping still names the same indexes.
        placed = False
        new_content = []
        for part in head_content:
            if isinstance(part, dict) and part.get("type") == "text" and not placed:
                new_content.append({"type": "text", "text": stub})
                placed = True
            elif isinstance(part, dict):
                # non-empty placeholder, same block kind (round 10, F1)
                new_content.append(placeholder_part(part, placeholder))
            else:
                new_content.append(part)
        if not placed:
            if new_content and isinstance(new_content[0], dict):
                new_content[0] = staged_stub(new_content[0], stub)
            else:
                new_content = [{"type": "text", "text": stub}]
        head_message["content"] = new_content
    else:
        head_message["content"] = stub
    summary = _group_summary(
        block_count,
        total_chars,
        [
            Candidate(key=m["key"], position=-1, block_index=-1, chars=m["chars"], uuid=m["uuid"], excerpt="")
            for m in members
        ],
        texts,
    )
    group = {
        "gid": gid,
        "label": label or "folded range",
        "project": project,
        "summary": summary,
        "chars": total_chars,
        "blocks": block_count,
        "first_line": first_line,
        "last_line": last_line,
        "members": members,
        "stub": stub,
        "individual_cost": 0,
        "collapsed_cost": len(stub),
        "range": True,
        "records": len(run),
        "human_messages": human_count,
    }
    index.add_group(group)
    claimed_line = pointer_line(stub)
    pointers.append(
        {
            "line": first_line if claimed_line is None else claimed_line,
            "names_line": claimed_line is not None,
            "record_line": first_line,
            "uuid": head_pointer["uuid"],
            "block_index": head_pointer["block_index"],
            "chars": head_pointer["chars"],
            "key": members[0]["key"] if members else "range:{}".format(gid),
            "group": gid,
        }
    )
    row = {
        "gid": gid,
        "first_line": first_line,
        "last_line": last_line,
        "records": len(run),
        "blocks": block_count,
        "human_messages": human_count,
        "chars": total_chars,
        "stub_chars": len(stub),
    }
    return row, group


# --------------------------------------------------------------------------
# the pass
# --------------------------------------------------------------------------


def compact(
    source: Path,
    out: Path,
    archive_dir: Path,
    *,
    keep_recent_records: int = DEFAULT_KEEP_RECENT_RECORDS,
    stub_over_chars: int = DEFAULT_STUB_OVER_CHARS,
    ceiling_tokens: int = DEFAULT_CEILING_TOKENS,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    ranker: DeciderRanker | None = None,
    on_indexed=None,
    harness: dict | None = None,
    pointer_source: str | None = None,
    group_pointers: bool = False,
    fold_prose: bool = False,
    group_min_members: int = POINTER_GROUP_MIN_MEMBERS,
    group_min_saving_chars: int = POINTER_GROUP_MIN_SAVING_CHARS,
    project: str = "",
    drop_ledger_attachments: bool = True,
    fixed_overhead_tokens: int | None = None,
    fold_attachment_content: bool | None = None,
) -> CompactResult:
    """Compact a transcript COPY into ``out``; never mutates ``source``.

    Round 19: ``fixed_overhead_tokens`` is the seat's MEASURED fixed reload
    (a fresh one-turn session's billed input); see ``fit_reload_model``.
    ``fold_attachment_content`` folds the content of old
    FOLDABLE_ATTACHMENT_TYPES records outside the recent tail into pointers,
    archived byte-exact in the index; the record and its uuid stay.

    ``ceiling_tokens`` is the COLD-RELOAD ceiling (70_000 by default) and
    ``harness`` is the measured baseline a resume pays before the conversation
    (see ``resolve_harness``).  The conversation is therefore allowed only
    ``ceiling - harness_tokens``; a total reload above the ceiling refuses.
    """
    source = Path(source).expanduser()
    out = Path(out).expanduser()
    archive_dir = Path(archive_dir).expanduser()
    harness_report = dict(harness or {})
    harness_tokens = max(0, int(harness_report.get("harness_tokens") or 0))
    conversation_budget_tokens = max(0, int(ceiling_tokens) - harness_tokens)
    pointer_name = str(pointer_source) if pointer_source else str(source)
    report: dict = {
        "schema": "dotcortex.offline-compact.v1",
        "source": str(source),
        "out": str(out),
        "archive": str(archive_dir),
        "ceiling_tokens": int(ceiling_tokens),
        "chars_per_token": float(chars_per_token),
        "tokenizer": tokenizer_label(chars_per_token),
        "token_estimate_basis": (
            "sum of message-text characters / chars_per_token; no provider tokenizer is invoked"
        ),
        "keep_recent_records": int(keep_recent_records),
        "stub_over_chars": int(stub_over_chars),
        "pointer_source": pointer_name,
        "harness_family": harness_report.get("harness_family"),
        "harness_scope": harness_report.get("harness_scope"),
        "harness_tokens": harness_tokens,
        "harness_chars": int(harness_report.get("harness_chars") or 0),
        "harness_index_tokens": int(harness_report.get("harness_index_tokens") or 0),
        "harness_source": harness_report.get("harness_source", "unaccounted:no-harness-supplied"),
        "harness_files": list(harness_report.get("harness_files") or []),
        "conversation_budget_tokens": conversation_budget_tokens,
    }

    if source.is_symlink() or not source.is_file():
        return CompactResult(False, "source-not-regular-file", report)
    if out == source:
        return CompactResult(False, "out-equals-source", report)
    if out.exists():
        return CompactResult(False, "out-exists", report)

    try:
        rows = load_records_with_lines(source)
        records = [record for _number, record in rows]
    except (OSError, ValueError) as error:
        report["error"] = type(error).__name__
        return CompactResult(False, "source-unreadable", report)

    try:
        chain_before, orphans = main_chain(records)
    except ChainError as error:
        report["chain_error"] = str(error)
        return CompactResult(False, "chain-broken-before", report)
    # A trailing orphan fragment is excluded from the working copy and reported
    # in full; the source file is never altered, so nothing is lost.
    excluded_positions = {item["position"] for item in orphans}
    report["orphans_excluded"] = orphans
    report["orphan_count"] = len(orphans)

    # What a resume actually LOADS: loader_visible_positions resolves the newest
    # compact_boundary, the preserved tail and the attached dependencies into a
    # set of source positions.  Records outside that view (pre-boundary history,
    # inactive side branches) are not counted below and eliding them saves
    # nothing -- a pointer into a record the resume never reads is a pointer to
    # nothing.  A view that cannot be resolved fails the pass loudly.
    try:
        view = loader_visible_positions(records, chain_before, excluded_positions)
    except ChainError as error:
        report["loader_view_error"] = str(error)
        return CompactResult(False, "loader-view-error", report)

    # Ledger attachments (see LEDGER_ATTACHMENT_TYPES) are archived whole and then
    # removed; the chain is closed over each one by pointing its children at its
    # parent.  The records list itself keeps its length so positions stay stable.
    # PROTECTED records (preserved messages, their anchor, and their attached
    # dependencies -- view.protected) are never dropped: the installed boundary
    # metadata names them, and a missing preserved UUID is fatal on resume (D1a).
    ledger_positions: set[int] = set()
    dropped_parent: dict[str, object] = {}
    if drop_ledger_attachments:
        for position, record in enumerate(records):
            payload = attachment_payload(record)
            if (
                payload is not None
                and payload.get("type") in LEDGER_ATTACHMENT_TYPES
                and position not in excluded_positions
                and position not in view.protected
                and isinstance(record.get("uuid"), str)
                and record.get("uuid")
            ):
                ledger_positions.add(position)
                dropped_parent[record["uuid"]] = record.get("parentUuid")

    visible = view.positions - excluded_positions - ledger_positions

    # Bunta's round-19 land-safety condition (Telegram 10666, the human-word
    # rule): hook_additional_context carries his voice transcripts, which are
    # human words, so attachment folding follows fold_prose unless a caller
    # sets it explicitly.
    if fold_attachment_content is None:
        # Keep the round-19 emergency safeguard: the shape-safe implementation
        # is available by explicit opt-in, but this repair alone does not enable
        # it automatically on live seats. Adoption remains a separate gate.
        fold_attachment_content = False

    # Round 19: old FOLDABLE_ATTACHMENT_TYPES records outside the recent tail
    # have their long strings folded in the write loop below (record and uuid
    # kept, payload archived byte-exact first).
    attachment_fold_positions: set[int] = set()
    if fold_attachment_content:
        attachment_tail_floor = len(records) - int(keep_recent_records)
        for position in visible:
            if position >= attachment_tail_floor or position >= len(records):
                continue
            payload = attachment_payload(records[position])
            if payload is not None and payload.get("type") in FOLDABLE_ATTACHMENT_TYPES:
                attachment_fold_positions.add(position)

    def resolve_parent(parent):
        seen = set()
        while isinstance(parent, str) and parent in dropped_parent and parent not in seen:
            seen.add(parent)
            parent = dropped_parent[parent]
        return parent

    identities_before = [
        (record.get("uuid"), resolve_parent(record.get("parentUuid")), record.get("timestamp"), record.get("type"))
        for position, record in enumerate(records)
        if position not in ledger_positions
    ]
    def operator_blocks(record):
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            return []
        content = message.get("content")
        if isinstance(content, str):
            return [content]
        return [part.get("text", "") for part in (content if isinstance(content, list) else [])
                if isinstance(part, dict) and part.get("type") == "text"]
    def operator_blocks_indexed(record):
        """(content-list block index, text) per human text block.

        Round 5 (item 2): the relocation gate needs STABLE keys, so blocks are
        indexed by their position in the content list (-1 for whole-string
        content, matching the candidate key "r<pos>-s") -- not by the compacted
        text-only index operator_blocks() returns.
        """
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            return []
        content = message.get("content")
        if isinstance(content, str):
            return [(-1, content)]
        if isinstance(content, list):
            return [(index, part.get("text", "")) for index, part in enumerate(content)
                    if isinstance(part, dict) and part.get("type") == "text"]
        return []
    human_before = [operator_blocks(record) for record in records]
    human_before_indexed = [operator_blocks_indexed(record) for record in records]
    non_context_chars = sum(
        len(json.dumps(record.get("message"))) if isinstance(record.get("message"), dict) else 0
        for record in records
        if not is_context_record(record)
    )
    report["non_context_chars_excluded"] = non_context_chars
    report["non_context_records_excluded"] = sum(1 for record in records if not is_context_record(record))
    chars_whole_file_before = sum(
        all_text(record) + attachment_chars(record) for record in records
    )
    # The conversation budget counts ONLY the visible records: what Claude does
    # not load on resume is neither counted nor elided.
    chars_before = sum(
        all_text(record) + attachment_chars(record)
        for position, record in enumerate(records)
        if position in visible
    )
    tokens_before = estimate_tokens(chars_before, chars_per_token)
    # R-0069: fit the measured seat overhead separately from conversation size.
    # Multiplying the entire transcript by the newest ratio incorrectly scales
    # the fixed system/tool/harness prompt as if it were conversation text.
    real_tokens, _newest_usage_basis = newest_usage_tokens(records, visible)
    fit_points, points_basis = usage_fit_points(records, chain_before, chars_per_token)
    fit = fit_reload_model(fit_points, harness_tokens, fixed_overhead_tokens)
    fixed_overhead = float(fit["fixed_overhead_tokens"])
    conversation_slope = float(fit["conversation_slope"])
    predicted_before = fixed_overhead + conversation_slope * tokens_before
    if conversation_slope > 0:
        calibrated_budget_tokens = max(
            0, int((float(ceiling_tokens) - fixed_overhead) / conversation_slope)
        )
    else:
        calibrated_budget_tokens = 0
    calibrated_tokens_before = int(math.ceil(predicted_before))
    calibration_basis = str(fit["fit_basis"])
    calibration_k = conversation_slope  # compatibility alias; no longer a ratio
    report.update(
        {
            "records": len(records),
            "chain_length": len(chain_before),
            "source_bytes": source.stat().st_size,
            "text_chars_before": chars_before,
            "text_chars_whole_file_before": chars_whole_file_before,
            "loader_visible_records": len(visible),
            "est_tokens_before": tokens_before,
            "real_context_tokens": real_tokens,
            "calibration_basis": calibration_basis,
            "calibration_k": round(calibration_k, 4),
            "fit_points": int(fit["fit_points"]),
            "fit_points_basis": points_basis,
            "fixed_overhead_tokens": fixed_overhead,
            "conversation_slope": conversation_slope,
            "fit_residual_tokens": fit["fit_residual_tokens"],
            "fit_F": fixed_overhead,
            "fit_a": conversation_slope,
            "fit_point_count": int(fit["fit_points"]),
            "fit_residual": fit["fit_residual_tokens"],
            "predicted_reload_tokens_before": int(math.ceil(predicted_before)),
            "calibrated_tokens_before": calibrated_tokens_before,
            "conversation_budget_tokens_calibrated": calibrated_budget_tokens,
        }
    )

    candidates = elidable_candidates(
        records, keep_recent_records, stub_over_chars, include_prose=fold_prose
    )
    # Elision candidates are the VISIBLE records.  Round 19: a PROTECTED record
    # (preserved, anchor, dependency) may have its CONTENT stubbed: D1a's rule
    # is that a preserved UUID must never go missing, and a per-block stub keeps
    # the record, its uuid, parentUuid, type and tool ids byte-exact.  Measured
    # on a real seat: the native boundary's 354 preserved records were 120k
    # chars that no ceiling could reach, and stubbing their content resumed
    # cleanly (RESUME-OK) and took the billed reload from 132,222 to 90,888.
    # Range folds still split around protected records, because a range empties
    # its members and folds their records together.
    candidates = [
        candidate
        for candidate in candidates
        if candidate.position in visible
    ]
    # The newest carried summary ("This session is being continued...") is the
    # one block that says what the work is. It stays verbatim: a pointer to it
    # would leave a resuming model with the last hour and not the week. Older
    # carried summaries are summaries of summaries and may become pointers.
    pinned_summary = newest_summary_position(records, excluded_positions)
    if pinned_summary is not None:
        candidates = [
            candidate
            for candidate in candidates
            if not (candidate.position == pinned_summary and candidate.block_index == -1)
        ]
    report["pinned_summary_position"] = pinned_summary
    report["elidable_candidates"] = len(candidates)
    report["fold_prose"] = bool(fold_prose)

    if candidates and ranker is not None:
        outcome = ranker.rank(candidates)
    else:
        outcome = RankOutcome(
            selector="fallback:no-decider-configured" if candidates else "fallback:no-candidates",
            status="unconfigured" if candidates else "empty",
        )
    report.update(
        {
            "selector": outcome.selector,
            "decider_status": outcome.status,
            "decider_endpoint": outcome.endpoint,
            "decider_latency_ms": outcome.latency_ms,
            "decider_answered": outcome.answered,
        }
    )
    scores = outcome.scores if outcome.usable else {}

    chosen, _projected = choose_elisions(
        candidates,
        chars_before,
        calibrated_budget_tokens,
        float(chars_per_token),
        scores,
        pointer_name=pointer_name,
        max_line=len(rows) + 1,
    )
    chosen_keys = {candidate.key: candidate for candidate in chosen}
    report["selected_for_elision"] = len(chosen)

    # Grouping is decided BEFORE anything is written: the group's summary has to
    # exist in the index before the first block that points at it can lose its
    # text, exactly as with an individual pointer.
    groups: list[dict] = []
    groups_by_id: dict[str, dict] = {}
    group_plan: dict[str, tuple[str, str]] = {}
    group_mismatches: list[dict] = []
    if group_pointers and chosen:
        grouping_texts: dict[str, str] = {}
        for candidate in chosen:
            record = records[candidate.position] if candidate.position < len(records) else None
            message = record.get("message") if isinstance(record, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            part = None
            if isinstance(content, list) and 0 <= candidate.block_index < len(content):
                part = content[candidate.block_index]
            if isinstance(part, dict):
                grouping_texts[candidate.key] = block_text(part)
            elif candidate.block_index == -1 and isinstance(content, str):
                grouping_texts[candidate.key] = content
        groups, group_plan = build_pointer_groups(
            rows,
            chosen,
            texts=grouping_texts,
            project=project,
            pointer_name=pointer_name,
            min_members=group_min_members,
            min_saving_chars=group_min_saving_chars,
        )
        groups_by_id = {group["gid"]: group for group in groups}
    report["pointer_groups_offered"] = len(groups)

    # Round 8: task labels for the range folds are read off the records BEFORE
    # the write loop stubs anything (a stubbed record no longer names its task).
    range_labels = task_labels(records)

    index_dir = archive_dir / "index"
    try:
        index = ElisionIndex(index_dir)
    except (OSError, sqlite3.Error) as error:
        report["error"] = "index-open-failed:{}".format(type(error).__name__)
        return CompactResult(False, "index-open-failed", report, index_path=index_dir)

    elided = 0
    rewritten_positions: set[int] = set()
    attachment_keys: list[str] = []
    attachment_originals: dict[str, str] = {}
    attachment_dropped_chars = 0
    attachments_folded = 0
    attachment_folded_chars = 0
    pointers: list[dict] = []
    relocated_human: list[dict] = []
    folded_prose = 0
    # Round 8: the converging fold state (planned and applied after the
    # per-block write loop, while the records are already stubbed in memory).
    range_rows: list[dict] = []
    range_groups: list[dict] = []
    folded_positions: set[int] = set()
    convergence_steps = 0
    tail_records_final = int(keep_recent_records)
    try:
        # The group summaries exist before any block may point at them.
        for group in groups:
            index.add_group(group)
        with out.open("w", encoding="utf-8") as handle:
            for position, (line_number, record) in enumerate(rows):
                if position in excluded_positions:
                    continue
                if position in ledger_positions:
                    # Archived and committed BEFORE the record is left out, the
                    # same rule as every elided block.
                    attachment_key = "r{}-att".format(position)
                    index.add(attachment_key, json.dumps(record["attachment"]), line_number)
                    attachment_keys.append(attachment_key)
                    attachment_originals[attachment_key] = json.dumps(record["attachment"])
                    attachment_dropped_chars += attachment_chars(record)
                    continue
                if position in attachment_fold_positions:
                    payload = record["attachment"]
                    original = json.dumps(payload)
                    attachment_key = "r{}-att".format(position)
                    stub = ATTACHMENT_FOLD_STUB.format(
                        chars=len(original), line=line_number,
                        name=Path(pointer_name).name, key=attachment_key,
                    )
                    folded_payload = fold_attachment_payload(payload, stub)
                    folded_json = json.dumps(folded_payload)
                    if len(folded_json) < len(original):
                        # Archived and committed BEFORE the payload shrinks.
                        index.add(attachment_key, original, line_number)
                        attachment_keys.append(attachment_key)
                        attachment_originals[attachment_key] = original
                        record["attachment"] = folded_payload
                        attachments_folded += 1
                        attachment_folded_chars += len(original) - len(folded_json)
                if dropped_parent:
                    record["parentUuid"] = resolve_parent(record.get("parentUuid"))
                message = record.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, str):
                    candidate = chosen_keys.get("r{}-s".format(position))
                    if candidate is not None:
                        text = content
                        index.add(candidate.key, text, line_number)
                        if on_indexed is not None:
                            on_indexed(candidate.key, text)
                        planned = group_plan.get(candidate.key)
                        group_id = None
                        if planned:
                            group_id, _role = planned
                            stub = group_stub_for(
                                group_id, groups_by_id[group_id], candidate, line_number, pointer_name
                            )
                        else:
                            stub = _stub_text(candidate, text, line_number, pointer_name)
                        message["content"] = stub
                        folded_prose += 1
                        if message.get("role") == "user":
                            relocated_human.append(
                                {
                                    "key": candidate.key,
                                    "hkey": "{}:-1".format(record.get("uuid")),
                                    "chars": len(text),
                                    "kind": "text",
                                    "text": text,
                                }
                            )
                        claimed_line = pointer_line(stub)
                        pointers.append(
                            {
                                "line": line_number if claimed_line is None else claimed_line,
                                "names_line": claimed_line is not None,
                                "record_line": line_number,
                                "uuid": candidate.uuid,
                                "block_index": -1,
                                "chars": len(text),
                                "key": candidate.key,
                                "group": group_id,
                            }
                        )
                        elided += 1
                        rewritten_positions.add(position)
                if isinstance(content, list):
                    for block_index, part in enumerate(content):
                        candidate = chosen_keys.get("r{}-{}".format(position, block_index))
                        if candidate is None or not isinstance(part, dict):
                            continue
                        text = block_text(part)
                        # 1. durable archive + FTS row, COMMITTED;
                        # 2. only then may the record lose the text.
                        index.add(candidate.key, text, line_number)
                        if on_indexed is not None:
                            on_indexed(candidate.key, text)
                        planned = group_plan.get(candidate.key)
                        group_id = None
                        if planned:
                            group_id, _role = planned
                            stub = group_stub_for(
                                group_id,
                                groups_by_id[group_id],
                                candidate,
                                line_number,
                                pointer_name,
                            )
                        else:
                            stub = _stub_text(candidate, text, line_number, pointer_name)
                        # The pointer goes back into the field that held the
                        # text (content / text / input), so the record still
                        # parses as the kind of block it was.
                        content[block_index] = staged_stub(part, stub)
                        kind = part.get("type")
                        if kind in PROSE_BLOCK_TYPES:
                            folded_prose += 1
                        # Only PROSE moves a human word: a tool_result in a
                        # user record is tool output, not something he typed.
                        if kind == "text" and isinstance(message, dict) and message.get("role") == "user":
                            relocated_human.append(
                                {
                                    "key": candidate.key,
                                    "hkey": "{}:{}".format(record.get("uuid"), block_index),
                                    "chars": len(text),
                                    "kind": kind,
                                    "text": text,
                                }
                            )
                        # The line the TEXT names, not the line we meant to name:
                        # verification must judge what the agent will actually
                        # read, so a stub that misstates its line is caught here.
                        claimed_line = pointer_line(stub)
                        pointers.append(
                            {
                                "line": line_number if claimed_line is None else claimed_line,
                                "names_line": claimed_line is not None,
                                "record_line": line_number,
                                "uuid": candidate.uuid,
                                "block_index": block_index,
                                "chars": len(text),
                                "key": candidate.key,
                                "group": group_id,
                            }
                        )
                        elided += 1
                        rewritten_positions.add(position)
                handle.write(json.dumps(record) + "\n")
                handle.flush()
        # Round 8 -- the converging fold.  Per-block elision alone cannot always
        # reach the ceiling (the stubs themselves, the verbatim prose and the
        # un-elidable records hold the remainder), so whole stretches of older
        # loader-visible records become ONE range pointer each, oldest first,
        # until the reload is under the ceiling.  Protected records split a
        # range; the recent tail shrinks only step by step, down to the floor.
        budget_chars = calibrated_budget_tokens * float(chars_per_token)
        chars_now = visible_text_chars(records, visible)
        # The range stub names the source file by its BASENAME: with hundreds of
        # small stretches (protected records split the chain) the full path in
        # every stub would itself become the payload.  Verification still runs
        # against the full pointer_source path.
        range_name = Path(pointer_name).name if pointer_name else "source.jsonl"
        # The fold runs only with prose folding on: its payload is the prose-
        # bearing stretches, and with fold_prose=0 the operator has forbidden
        # exactly that relocation, so no range folds.  Round 10 (F2): that no
        # longer means refusal -- a big per-block cut with no range fold still
        # installs over-ceiling (one OPERATOR_ALERT); only a result that is
        # NOT smaller than the source refuses with ceiling-not-met.
        while bool(fold_prose) and chars_now > budget_chars:
            foldable = [
                position
                for position in foldable_positions(
                    records,
                    visible=visible,
                    protected=view.protected,
                    pinned_summary=pinned_summary,
                    tail_start=len(records) - tail_records_final,
                    fold_prose=bool(fold_prose),
                )
                if position not in folded_positions
            ]
            # Round 11 (R-0069): tool_use/tool_result PAIRS fold together --
            # a pair straddling a range edge moves the edge (the runs merge)
            # instead of losing both halves.
            runs = runs_keep_tool_pairs_whole(
                records,
                contiguous_runs(sorted(visible), foldable),
                pinned_summary=pinned_summary,
            )
            # the oldest stretch that still carries text, folded whole --
            # repeated until the reload is under the ceiling or only the
            # recent tail remains; stretches of empty records are stepped
            # over (they merge runs) but never folded on their own
            run = next(
                (
                    candidate
                    for candidate in runs
                    if sum(record_text_chars(records[p]) for p in candidate) > 0
                ),
                None,
            )
            if run is not None:
                gid = "g{:02d}".format(len(groups) + len(range_groups) + 1)
                label = range_labels[run[0]] if run[0] < len(range_labels) else ""
                row, group = fold_range(
                    index,
                    records,
                    rows,
                    run,
                    chosen_keys=chosen_keys,
                    relocated_human=relocated_human,
                    pointers=pointers,
                    gid=gid,
                    pointer_name=range_name,
                    project=project,
                    label=label,
                )
                range_rows.append(row)
                range_groups.append(group)
                folded_positions.update(run)
                rewritten_positions.update(run)
                convergence_steps += 1
                chars_now = visible_text_chars(records, visible)
                continue
            if tail_records_final > RANGE_TAIL_FLOOR:
                tail_records_final -= 1
                convergence_steps += 1
                continue
            break
        if folded_positions:
            # The working copy was written in its pre-fold shape; rewrite it once
            # so out carries the range stubs and the empty member contents.
            with out.open("w", encoding="utf-8") as handle:
                for position, (_line_number, record) in enumerate(rows):
                    if position in excluded_positions or position in ledger_positions:
                        continue
                    handle.write(json.dumps(record) + "\n")
                    handle.flush()
        group_mismatches = verify_groups(index, groups) if groups else []
        if range_groups:
            group_mismatches = group_mismatches + verify_groups(index, range_groups)
        relocated_missing = [
            item["key"] for item in relocated_human if index.body(item["key"]) is None
        ]
        # Operator ruling (Telegram 10666): the original text is kept in memory
        # (item["text"]) so the relocation can be PROVEN byte-exact -- any index
        # body that differs from the text that left the working copy is listed
        # here, and nothing ships while this list is non-empty.
        relocated_mismatch = [
            item["key"]
            for item in relocated_human
            if index.body(item["key"]) != item["text"]
        ]
        attachment_index_missing = [key for key in attachment_keys
                                    if index.body(key) != attachment_originals[key]]
    except (OSError, sqlite3.Error) as error:
        try:
            out.unlink()
        except OSError:
            pass
        report["error"] = "elision-failed:{}".format(type(error).__name__)
        report["elided_blocks"] = 0
        return CompactResult(False, "index-or-write-failed", report, index_path=index_dir)
    finally:
        # Whatever happens above (including a bug in a caller hook), the index
        # handle is closed with the pass: a leaked sqlite handle here would
        # leave a journal behind in a directory the caller owns.
        try:
            index.close()
        except (OSError, sqlite3.Error):
            pass

    kept_records = [
        record
        for position, record in enumerate(records)
        if position not in excluded_positions and position not in ledger_positions
    ]
    chars_after = sum(
        all_text(record) + attachment_chars(record)
        for position, record in enumerate(records)
        if position in visible
    )
    chars_whole_file_after = sum(
        all_text(record) + attachment_chars(record) for record in kept_records
    )
    os.chmod(out, 0o600)
    tokens_after = estimate_tokens(chars_after, chars_per_token)
    identities_after = identity_snapshot(
        [record for position, record in enumerate(records) if position not in ledger_positions]
    )
    human_changed = sum(
        sum(a != b for a, b in zip(before, operator_blocks(record)))
        + abs(len(before) - len(operator_blocks(record)))
        for before, record in zip(human_before, records)
    )
    # Round 5 (item 2): the exact SET of changed human blocks as stable keys
    # (record uuid plus content-list block index), so the install gate can prove
    # the changed blocks are exactly the relocated ones -- not just equal in
    # count.
    human_changed_keys = []
    for before, record in zip(human_before_indexed, records):
        before_map = dict(before)
        after_map = dict(operator_blocks_indexed(record))
        uuid = record.get("uuid") if isinstance(record, dict) else None
        # Only a text block that existed in the source can represent a human
        # word that moved.  A folded image/attachment may be represented by a
        # text placeholder at the same content-list index; that synthetic text
        # must not become a spurious changed-human key.
        for block_index in before_map:
            if before_map.get(block_index) != after_map.get(block_index):
                human_changed_keys.append("{}:{}".format(uuid, block_index))
    # Every elision stub and group description must sit in a record the model
    # reads: a stub in a logging record is a pointer to nothing.  Only a record
    # THIS pass rewrote can hold such a stub.  A logging record that merely
    # quotes the stub text (a session that read this engine's source) was never
    # rewritten, and counting it made the pass refuse every such transcript.
    unreadable_stub_records = [
        position
        for position, record in enumerate(records)
        if position in rewritten_positions
        and position not in excluded_positions
        and not is_context_record(record)
        and "[elided" in json.dumps(record.get("message"))
    ]
    report["index_unreadable_records"] = unreadable_stub_records[:10]
    try:
        chain_after = parent_chain(kept_records)
    except ChainError as error:
        report["chain_error"] = str(error)
        chain_after = []

    # D1b: the resolver re-checks its OWN OUTPUT.  The loader view is re-run on
    # the records as written; a ChainError, or a boundary / anchor / preserved
    # uuid set that moved, refuses the install -- that is the only proof that
    # what ships still resumes the way the input did.
    loader_view_changed: str | None = None
    try:
        out_chain, _out_orphans = main_chain(kept_records)
        out_view = loader_visible_positions(kept_records, out_chain, set())
        if (
            out_view.boundary_uuid != view.boundary_uuid
            or out_view.anchor_uuid != view.anchor_uuid
            or out_view.preserved_uuids != view.preserved_uuids
        ):
            loader_view_changed = "boundary-anchor-or-preserved-changed"
    except ChainError as error:
        report["loader_view_error_after"] = str(error)
        loader_view_changed = "loader-view-unresolvable-after-write"
    report["loader_view_recheck"] = loader_view_changed or "unchanged"

    # Every pointer is a promise about a line on disk: re-read it and check the
    # record it names.  A mismatch means the pointer lies, so nothing ships.
    verification_path = source
    verification_basis = "copy"
    if pointer_source:
        promised = Path(str(pointer_source)).expanduser()
        try:
            if promised.is_file() and not promised.is_symlink():
                verification_path = promised
                verification_basis = "pointer-source"
        except OSError:
            pass
    pointer_mismatches = verify_pointers(verification_path, pointers) if pointers else []
    mismatched_keys = {item.get("key") for item in pointer_mismatches}
    pointers_verified = sum(1 for pointer in pointers if pointer.get("key") not in mismatched_keys)

    predicted_after = fixed_overhead + conversation_slope * tokens_after
    total_reload_tokens = int(math.ceil(predicted_after))
    # R-0069: the fitted fixed overhead plus fitted conversation component is
    # the cold-reload total the seat will really pay.
    calibrated_tokens_after = total_reload_tokens
    ceiling_met = (
        predicted_after <= int(ceiling_tokens)
        and tokens_after <= calibrated_budget_tokens
        and chars_after <= calibrated_budget_tokens * float(chars_per_token)
    )
    # Round 8 + round 10 (F2): a large cut always installs.  When the result IS
    # smaller than the source but the ceiling is still not met -- every older
    # stretch folded and the tail at its floor, or a big per-block cut with no
    # range fold at all (fold_prose off) -- the smallest result ships anyway
    # and claude-warm raises one OPERATOR_ALERT.
    report["ceiling_reason"] = None
    if fixed_overhead >= int(ceiling_tokens):
        report["ceiling_reason"] = "overhead-exceeds-ceiling"
    elif not ceiling_met and chars_after < chars_before:
        report["ceiling_reason"] = "tail-exceeds-ceiling"
    report.update(
        {
            "elided_blocks": elided,
            "kept_verbatim": len(candidates) - elided,
            "text_chars_after": chars_after,
            "text_chars_whole_file_after": chars_whole_file_after,
            "est_tokens_after": tokens_after,
            "total_reload_tokens": total_reload_tokens,
            "predicted_reload_tokens": total_reload_tokens,
            "predicted_reload": total_reload_tokens,
            "calibrated_tokens_after": total_reload_tokens,
            "calibrated_total_reload_tokens": calibrated_tokens_after,
            "size_after_bytes": out.stat().st_size,
            "ceiling_met": ceiling_met,
            "ceiling_headroom_tokens": int(ceiling_tokens) - calibrated_tokens_after,
            "chain_length_after": len(chain_after),
            "attachment_records_dropped": len(ledger_positions),
            "dropped_ledger_uuids": sorted(dropped_parent),
            "attachment_chars_dropped": attachment_dropped_chars,
            "attachments_folded": attachments_folded,
            "attachment_chars_folded": attachment_folded_chars,
            "attachment_index_missing": attachment_index_missing[:10],
            "human_words_changed": human_changed,
            "human_words_changed_keys": sorted(set(human_changed_keys)),
            "human_blocks_relocated_keys": sorted({item["hkey"] for item in relocated_human}),
            "identity_preserved": identities_before == identities_after,
            "pointer_stubs": elided,
            "pointers_verified": pointers_verified,
            "pointer_mismatch_count": len(pointer_mismatches),
            "pointer_mismatches": pointer_mismatches[:10],
            "pointer_verification_basis": verification_basis,
            "index_path": str(index_dir),
            "index_entries": elided,
            "fold_prose": bool(fold_prose),
            "prose_blocks_folded": folded_prose,
            "human_blocks_relocated": len(relocated_human),
            "human_relocation_missing": relocated_missing[:10],
            "human_relocation_mismatch": relocated_mismatch[:10],
            "pointer_groups": len(groups),
            "range_folds": len(range_rows),
            "ranges": range_rows,
            "tail_records_final": tail_records_final,
            "convergence_steps": convergence_steps,
            "range_blocks_archived": sum(int(row.get("blocks") or 0) for row in range_rows),
            "pointer_group_blocks": sum(len(group.get("members") or []) for group in groups),
            "pointer_group_stub_chars": sum(len(str(group.get("stub", ""))) for group in groups),
            "pointer_group_saved_chars": sum(
                int(group.get("individual_cost") or 0) - int(group.get("collapsed_cost") or 0)
                for group in groups
            ),
            "group_mismatch_count": len(group_mismatches),
            "group_mismatches": group_mismatches[:10],
            "pointer_groups_detail": [
                {
                    "gid": group["gid"],
                    "label": group["label"],
                    "project": group["project"],
                    "summary": group["summary"],
                    "blocks": group["blocks"],
                    "chars": group["chars"],
                    "first_line": group["first_line"],
                    "last_line": group["last_line"],
                }
                for group in groups
            ],
        }
    )

    archive_dir.mkdir(parents=True, exist_ok=True)
    report_path = archive_dir / "compaction-report.json"
    report_path.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    os.chmod(report_path, 0o600)
    report["report_path"] = str(report_path)

    expected_chain_after = [uuid for uuid in chain_before if uuid not in dropped_parent]
    reason = None
    if loader_view_changed:
        # What was written no longer resolves to the same resume view: refuse.
        reason = "loader-view-changed"
        try:
            out.unlink()
        except OSError:
            pass
    elif not report["identity_preserved"]:
        reason = "identity-not-preserved"
    elif human_changed and (relocated_missing or relocated_mismatch or not fold_prose):
        # A human word may leave the working copy only by becoming an indexed
        # pointer whose text is BYTE-EXACT in the index: a missing body, or a
        # body that differs by a single byte, means nothing ships.
        reason = "human-words-changed"
        try:
            out.unlink()
        except OSError:
            pass
    elif chain_after != expected_chain_after:
        reason = "chain-changed"
    elif attachment_index_missing:
        reason = "attachment-index-missing"
        try:
            out.unlink()
        except OSError:
            pass
    elif pointer_mismatches:
        # A pointer that names the wrong line is worse than no compaction: the
        # agent would be sent to text that is not its own.  Nothing ships.
        reason = "pointer-mismatch"
        try:
            out.unlink()
        except OSError:
            pass
    elif group_mismatches:
        # A group stub that the index cannot expand is a dead end: it says
        # "group g07" and there is no g07 to read.  Nothing ships.
        reason = "group-mismatch"
        try:
            out.unlink()
        except OSError:
            pass
    elif unreadable_stub_records:
        reason = "index-unreadable"
        try:
            out.unlink()
        except OSError:
            pass
    elif not ceiling_met:
        if report.get("ceiling_reason") in {"tail-exceeds-ceiling", "overhead-exceeds-ceiling"}:
            # Round 8: the fold cut, but the tail alone still exceeds the
            # ceiling -- install anyway (the caller alarms over-ceiling).  A
            # fixed overhead over the ceiling likewise installs the maximal
            # fold and raises one explicit overhead alarm.
            reason = None
        else:
            # the folded result is not smaller than the source: refuse
            reason = "ceiling-not-met"
    elif elided == 0 and not range_rows:
        reason = "no-elision-needed"
    return CompactResult(
        reason is None,
        reason,
        report,
        out_path=None if reason else out,
        index_path=index_dir,
    )


# --------------------------------------------------------------------------
# page cut: whole old turns leave the loaded chain in one cut (pi-context-paging)
# --------------------------------------------------------------------------
#
# Mètsàtron's reference design (Telegram 5608; r/PiCodingAgent 1xq1hrq,
# pi-context-paging): keep the full history on disk, drop whole old turns in
# ONE cut, leave a short orientation note, and let the seat search and read
# what was dropped.  Nothing is summarised and nothing is edited.
#
# Mechanism.  The loader resumes by walking parentUuid from the tip.  The cut
# re-parents the first kept turn's opening record onto one new note record
# whose parentUuid is null, so the walk stops at the note.  Every source
# record stays in the file byte-exact (only the kept turn's parentUuid
# changes), so the paged turns are still on disk at the same line numbers, and
# each paged turn plus every paged human block is archived and FTS-indexed
# BEFORE the output is written.  Unlike the record folds above, a paged record
# leaves no placeholder in context: that per-record residue (about 1,500
# stubs on Auryn's seat, 3 Dec) is what kept seats above the ceiling.

PAGE_NOTE_MARK = "dotcortexPageNote"
PAGE_NOTE_PREFIX = "[paged context]"
PAGE_NOTE_MAX_LABELS = 25
PAGE_NOTE_LABEL_CHARS = 110
DEFAULT_PAGE_FILL = 0.5
DEFAULT_PAGE_MIN_KEEP_TURNS = 1


def _content_parts(record: dict) -> list:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def is_page_turn_start(record: dict) -> bool:
    """True when a cut may begin at this record.

    A turn opens with a user record that carries words and answers no tool
    call: a record holding a tool_result would lose its tool_use to the cut.
    Continuation summaries and an earlier page note are bookkeeping, not
    turns, so a cut never starts on one of them.
    """
    if record.get("type") != "user" or record.get("isSidechain"):
        return False
    if record.get("isCompactSummary") or record.get(PAGE_NOTE_MARK):
        return False
    message = record.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    parts = _content_parts(record)
    if any(isinstance(part, dict) and part.get("type") == "tool_result" for part in parts):
        return False
    return any(
        isinstance(part, dict) and part.get("type") == "text"
        and isinstance(part.get("text"), str) and part["text"].strip()
        for part in parts
    )


def _turn_label(record: dict) -> str:
    text = " ".join(human_text(record).split())
    if len(text) > PAGE_NOTE_LABEL_CHARS:
        text = text[: PAGE_NOTE_LABEL_CHARS - 1].rstrip() + "…"
    return text


def _turn_body(records: list[dict], positions: list[int]) -> str:
    """Everything the model read in one paged turn, as plain text, in order."""
    lines: list[str] = []
    for position in positions:
        record = records[position]
        role = record.get("type") or "?"
        payload = attachment_payload(record)
        if payload is not None:
            lines.append("[attachment {}] {}".format(
                payload.get("type"), json.dumps(payload, ensure_ascii=False)[:20000]))
            continue
        for part in _content_parts(record):
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind == "text" and isinstance(part.get("text"), str):
                lines.append("[{}] {}".format(role, part["text"]))
            elif kind == "tool_use":
                lines.append("[{} tool_use {}] {}".format(role, part.get("name"), block_text(part)))
            elif kind == "tool_result":
                lines.append("[tool_result] {}".format(text_of_part(part)))
            elif kind in ("thinking", "redacted_thinking"):
                continue
            else:
                lines.append("[{} {}] {}".format(role, kind, text_of_part(part)))
    return "\n".join(lines)


def page_note_text(
    *,
    turns: list[dict],
    paged_records: int,
    first_line: int | None,
    last_line: int | None,
    pointer_name: str,
    archive_dir: Path,
    pinned: list[dict] | None = None,
    facts: list[str] | None = None,
) -> str:
    """The deterministic orientation note: counts, where, how, and labels."""
    first_ts = turns[0].get("timestamp") if turns else None
    last_ts = turns[-1].get("timestamp") if turns else None
    lines = [
        PAGE_NOTE_PREFIX + " Earlier turns of this conversation were paged out of context in one cut, "
        "so the reload stays under the ceiling. Nothing was summarised or edited.",
        "Paged: {} turns, {} records, {} to {}; on disk byte-exact in {} (lines {:,} to {:,}).".format(
            len(turns), paged_records, first_ts or "?", last_ts or "?", pointer_name,
            first_line or 0, last_line or 0,
        ),
        "Read them back when you need them:",
        "  claude-compact-index --archive {} find \"<words>\"".format(archive_dir),
        "  claude-compact-index --archive {} show --key <turn key>".format(archive_dir),
        "Most recent paged turns, oldest first (key, line, time, opening words):",
    ]
    for turn in turns[-PAGE_NOTE_MAX_LABELS:]:
        lines.append("  {} line {:,} {}: {}".format(
            turn["key"], turn["line"], turn.get("timestamp") or "?", turn["label"] or "(no words)"))
    if len(turns) > PAGE_NOTE_MAX_LABELS:
        lines.append("  ({} older paged turns are in the index too.)".format(
            len(turns) - PAGE_NOTE_MAX_LABELS))
    if facts:
        kept_facts: list[str] = []
        budget = SCRATCH_PAD_MAX_CHARS
        for fact in reversed(facts):
            if len(fact) + 3 > budget:
                break
            kept_facts.append(fact)
            budget -= len(fact) + 3
        kept_facts.reverse()
        lines.append("Your scratch pad (facts you saved; add with claude-compact-pin fact add):")
        if len(kept_facts) < len(facts):
            lines.append("  ({} older facts did not fit; claude-compact-pin fact list shows all.)".format(
                len(facts) - len(kept_facts)))
        for fact in kept_facts:
            lines.append("  - " + fact)
    if pinned:
        lines.append("Pinned turns kept in full below this note (unpin with claude-compact-pin):")
        for pin in pinned:
            lines.append("  {} {}: {}".format(
                str(pin.get("uuid"))[:8], pin.get("timestamp") or "?", pin.get("label") or "(no words)"))
    return "\n".join(lines)


PIN_STORE_SCHEMA = "dotcortex.compaction-pins.v1"


def pin_store_root() -> Path:
    override = os.environ.get("DOTCORTEX_COMPACTION_PINS")
    return Path(override) if override else Path.home() / ".local/state/dotcortex/compaction-pins"


def pin_store_path(session_id: str, root: Path | None = None) -> Path:
    if not isinstance(session_id, str) or not UUID4_RE.fullmatch(session_id):
        raise ValueError("session id must be a canonical uuid4: {!r}".format(session_id))
    return Path(root or pin_store_root()) / "{}.json".format(session_id)


# The scratch pad (Mètsàtron, 30 Nov, to Auryn): facts the seat noted from
# its tool calls -- a file name, a client fact, the part of a listing that
# mattered -- must outlive the fold, so the seat never has to guess them from
# memory.  They live in the same per-session store as the pins and every page
# cut writes them into the note word for word, so they stay in context.
SCRATCH_PAD_MAX_CHARS = 6000


def load_store(session_id: str, root: Path | None = None) -> dict:
    try:
        data = json.loads(pin_store_path(session_id, root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pins": [], "facts": []}
    if not isinstance(data, dict):
        return {"pins": [], "facts": []}
    return {"pins": [p for p in data.get("pins") or [] if isinstance(p, dict) and isinstance(p.get("uuid"), str)],
            "facts": [f for f in data.get("facts") or [] if isinstance(f, dict) and isinstance(f.get("text"), str)]}


def save_store(session_id: str, store: dict, root: Path | None = None) -> Path:
    path = pin_store_path(session_id, root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps({"schema": PIN_STORE_SCHEMA, "session_id": session_id,
                                     "pins": store.get("pins") or [], "facts": store.get("facts") or []},
                                    indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return path


def load_pins(session_id: str, root: Path | None = None) -> list[str]:
    """The turn-opening uuids the seat pinned; [] when none or unreadable."""
    return [p["uuid"] for p in load_store(session_id, root)["pins"]]


def save_pins(session_id: str, pins: list[dict], root: Path | None = None) -> Path:
    store = load_store(session_id, root)
    store["pins"] = pins
    return save_store(session_id, store, root)


def load_facts(session_id: str, root: Path | None = None) -> list[str]:
    """The seat's scratch-pad facts, oldest first; [] when none or unreadable."""
    return [f["text"] for f in load_store(session_id, root)["facts"]]


def page_cut(
    source: Path,
    out: Path,
    archive_dir: Path,
    *,
    ceiling_tokens: int = DEFAULT_CEILING_TOKENS,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    harness: dict | None = None,
    pointer_source: str | None = None,
    fixed_overhead_tokens: int | None = None,
    fill: float = DEFAULT_PAGE_FILL,
    min_keep_turns: int = DEFAULT_PAGE_MIN_KEEP_TURNS,
    note_uuid: str | None = None,
    pinned_uuids=None,
    facts: list[str] | None = None,
) -> CompactResult:
    """Page whole old turns out of a transcript COPY into ``out``.

    Returns the same CompactResult/report keys claude-warm gates on, so the
    ceiling, human-word and identity gates judge a page cut exactly as they
    judge a fold.  ``fill`` is the share of the room between the fixed
    overhead and the ceiling that the kept turns may use after the cut, so a
    seat is not paged again on its very next turn.
    """
    import uuid as _uuid

    source = Path(source).expanduser()
    out = Path(out).expanduser()
    archive_dir = Path(archive_dir).expanduser()
    harness_report = dict(harness or {})
    harness_tokens = max(0, int(harness_report.get("harness_tokens") or 0))
    pointer_name = str(pointer_source) if pointer_source else str(source)
    report: dict = {
        "schema": "dotcortex.offline-compact.v1",
        "strategy": "page",
        "source": str(source),
        "out": str(out),
        "archive": str(archive_dir),
        "ceiling_tokens": int(ceiling_tokens),
        "chars_per_token": float(chars_per_token),
        "tokenizer": tokenizer_label(chars_per_token),
        "pointer_source": pointer_name,
        "harness_tokens": harness_tokens,
        "harness_source": harness_report.get("harness_source", "unaccounted:no-harness-supplied"),
        "page_fill": float(fill),
        "selector": "page-cut",
        "decider_status": "not-used",
    }
    if source.is_symlink() or not source.is_file():
        return CompactResult(False, "source-not-regular-file", report)
    if out == source:
        return CompactResult(False, "out-equals-source", report)
    if out.exists():
        return CompactResult(False, "out-exists", report)
    try:
        rows = load_records_with_lines(source)
    except (OSError, ValueError) as error:
        report["error"] = type(error).__name__
        return CompactResult(False, "source-unreadable", report)
    records = [record for _number, record in rows]
    line_of = [number for number, _record in rows]
    try:
        chain_before, orphans = main_chain(records)
    except ChainError as error:
        report["chain_error"] = str(error)
        return CompactResult(False, "chain-broken-before", report)
    excluded = {item["position"] for item in orphans}
    report["orphan_count"] = len(orphans)
    try:
        view = loader_visible_positions(records, chain_before, excluded)
    except ChainError as error:
        report["loader_view_error"] = str(error)
        return CompactResult(False, "loader-view-error", report)
    # A native boundary with PRESERVED messages reorders the resume (they are
    # spliced in after the anchor).  A cut is allowed only at a foreground turn
    # AFTER the spliced block, so the new chain never passes through it; the
    # boundary, anchor and preserved messages are paged with the old turns.
    chain = list(view.chain)  # resume order, oldest first
    positions_by_uuid = {
        record["uuid"]: position for position, record in enumerate(records)
        if position not in excluded and isinstance(record.get("uuid"), str) and record["uuid"]
    }

    def loaded_chars(chain_positions: list[int]) -> tuple[int, frozenset[int]]:
        deps = _context_dependencies(records, positions_by_uuid, tuple(chain_positions))
        loaded = set(chain_positions) | set(deps)
        return sum(all_text(records[p]) + attachment_chars(records[p]) for p in loaded), frozenset(loaded)

    chars_before, loaded_before = loaded_chars(chain)
    tokens_before = estimate_tokens(chars_before, chars_per_token)
    real_tokens, _basis = newest_usage_tokens(records, view.positions)
    fit_points, points_basis = usage_fit_points(records, chain_before, chars_per_token)
    fit = fit_reload_model(fit_points, harness_tokens, fixed_overhead_tokens)
    fixed = float(fit["fixed_overhead_tokens"])
    slope = float(fit["conversation_slope"])
    predicted_before = fixed + slope * tokens_before
    room = max(0.0, float(ceiling_tokens) - fixed)
    target_tokens = fixed + room * max(0.05, min(1.0, float(fill)))
    report.update({
        "records": len(records),
        "chain_length": len(chain_before),
        "source_bytes": source.stat().st_size,
        "loader_visible_records": len(loaded_before),
        "text_chars_before": chars_before,
        "est_tokens_before": tokens_before,
        "real_context_tokens": real_tokens,
        "fixed_overhead_tokens": fixed,
        "conversation_slope": slope,
        "calibration_k": round(slope, 4),
        "calibration_basis": str(fit["fit_basis"]),
        "fit_points": int(fit["fit_points"]),
        "fit_points_basis": points_basis,
        "fit_residual_tokens": fit["fit_residual_tokens"],
        "predicted_reload_tokens_before": int(math.ceil(predicted_before)),
        "page_target_tokens": int(math.ceil(target_tokens)),
    })
    if predicted_before <= int(ceiling_tokens):
        report.update({"est_tokens_after": tokens_before,
                       "total_reload_tokens": int(math.ceil(predicted_before)),
                       "calibrated_total_reload_tokens": int(math.ceil(predicted_before)),
                       "ceiling_met": True, "elided_blocks": 0, "index_entries": 0})
        return CompactResult(False, "no-elision-needed", report)

    preserved_positions = {
        positions_by_uuid[u] for u in view.preserved_uuids if u in positions_by_uuid
    }
    if view.anchor_uuid in positions_by_uuid:
        preserved_positions.add(positions_by_uuid[view.anchor_uuid])
    spliced_floor = max(
        (i for i, position in enumerate(chain) if position in preserved_positions), default=-1
    )
    starts = [
        i for i, position in enumerate(chain)
        if i > spliced_floor and is_page_turn_start(records[position])
    ]
    report["turn_starts"] = len(starts)
    keep_turns = max(1, int(min_keep_turns))
    if len(starts) < keep_turns:
        report["page_reason"] = "too-few-turns"
        return CompactResult(False, "page-no-turn-boundary", report)
    newest_allowed = starts[-keep_turns]
    note_allowance = 600 * PAGE_NOTE_MAX_LABELS // 4 + 2000 + min(
        SCRATCH_PAD_MAX_CHARS, sum(len(f) + 3 for f in (facts or []) if isinstance(f, str)))

    def turn_range(start_index: int) -> list[int]:
        following = [i for i in starts if i > start_index]
        return chain[start_index:(following[0] if following else len(chain))]

    def cost_fits(positions: list[int]) -> bool:
        chars, _loaded = loaded_chars(positions)
        return fixed + slope * estimate_tokens(chars + note_allowance, chars_per_token) <= target_tokens

    # R-0075 pins: the seat names turns (by the uuid of the record that opens
    # them) that should survive the cut.  A pinned turn is kept ahead of any
    # newer unpinned turn; when they do not all fit, the OLDEST pins go first.
    wanted = {str(u) for u in (pinned_uuids or ()) if isinstance(u, str) and u}
    pinned_starts = [i for i in starts if i < newest_allowed and records[chain[i]].get("uuid") in wanted]
    known = {records[chain[i]].get("uuid") for i in starts}
    report["pins_requested"] = len(wanted)
    report["pins_unknown"] = sorted(wanted - known)[:10]
    chain_order = {position: i for i, position in enumerate(chain)}
    base = chain[newest_allowed:]
    selected_pins: list[int] = []
    for start_index in sorted(pinned_starts, reverse=True):
        trial = sorted(set(base).union(*[turn_range(i) for i in selected_pins + [start_index]]),
                       key=chain_order.__getitem__)
        if cost_fits(trial):
            selected_pins.append(start_index)
    report["pins_dropped_no_room"] = len(pinned_starts) - len(selected_pins)

    def kept_for(suffix_start: int) -> list[int]:
        pins = [i for i in sorted(selected_pins) if i < suffix_start]
        positions: list[int] = []
        for i in pins:
            positions.extend(turn_range(i))
        return positions + chain[suffix_start:]

    # The kept suffix only shrinks as the cut moves newer, so the OLDEST start
    # that fits is found by binary search (each probe resolves dependencies
    # once; a linear scan was 214 s on a 34 MB seat).
    candidates = [i for i in starts if 0 < i <= newest_allowed]
    if not candidates:
        report["page_reason"] = "no-turn-boundary"
        return CompactResult(False, "page-no-turn-boundary", report)
    low, high = 0, len(candidates) - 1
    chosen = None
    while low <= high:
        middle = (low + high) // 2
        if cost_fits(kept_for(candidates[middle])):
            chosen = candidates[middle]
            high = middle - 1
        else:
            low = middle + 1
    if chosen is None:
        chosen = candidates[-1]
    kept_pins = [i for i in sorted(selected_pins) if i < chosen]
    segments = [turn_range(i) for i in kept_pins] + [chain[chosen:]]
    kept_chain = [p for segment in segments for p in segment]
    first_kept = kept_chain[0]
    _kept_chars, kept_loaded = loaded_chars(kept_chain)
    paged_loaded = sorted(set(loaded_before) - set(kept_loaded))
    report["pins_kept"] = len(kept_pins)

    # Pairing proof: no kept tool_result may lose its tool_use, and no kept
    # tool_use may lose its result.  A cut at a turn start satisfies this by
    # construction; checking it makes the construction falsifiable.
    def tool_ids(positions, kind, field):
        found = set()
        for p in positions:
            for part in _content_parts(records[p]):
                if isinstance(part, dict) and part.get("type") == kind and isinstance(part.get(field), str):
                    found.add(part[field])
        return found
    kept_uses = tool_ids(kept_loaded, "tool_use", "id")
    kept_results = tool_ids(kept_loaded, "tool_result", "tool_use_id")
    if kept_results - kept_uses:
        report["page_orphan_results"] = sorted(kept_results - kept_uses)[:10]
        return CompactResult(False, "page-splits-tool-pair", report)

    # Group the paged chain into turns, archive each, and archive every paged
    # human block under the gate's own key BEFORE anything is written.
    index = ElisionIndex(archive_dir)
    turns: list[dict] = []
    turn_bounds = [i for i in starts if i < chosen]
    if not turn_bounds or turn_bounds[0] != 0:
        turn_bounds = [0] + turn_bounds
    by_turn: list[list[int]] = []
    for n, begin in enumerate(turn_bounds):
        end = turn_bounds[n + 1] if n + 1 < len(turn_bounds) else chosen
        by_turn.append(chain[begin:end])
    # dependencies (attachments, split responses) travel with their turn
    owner = {}
    for n, members in enumerate(by_turn):
        for p in members:
            owner[p] = n
    for p in paged_loaded:
        if p in owner:
            continue
        parent = records[p].get("parentUuid")
        parent_pos = positions_by_uuid.get(parent) if isinstance(parent, str) else None
        owner[p] = owner.get(parent_pos, 0)
    turn_members: list[list[int]] = [[] for _ in by_turn]
    for p in sorted(paged_loaded):
        turn_members[owner.get(p, 0)].append(p)

    relocated_keys: list[str] = []
    changed_keys: list[str] = []
    originals: dict[str, str] = {}
    index_entries = 0
    for n, members in enumerate(turn_members):
        if not members:
            continue
        head = records[by_turn[n][0]] if by_turn[n] else records[members[0]]
        key = "turn-{}".format(str(head.get("uuid") or n)[:8])
        index.add(key, _turn_body(records, members), line_of[members[0]])
        index_entries += 1
        turns.append({
            "key": key,
            "line": line_of[members[0]],
            "timestamp": head.get("timestamp"),
            "label": _turn_label(head) if is_page_turn_start(head) else "",
        })
        for p in members:
            record = records[p]
            message = record.get("message")
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = message.get("content")
            blocks = ([(-1, content)] if isinstance(content, str) else [
                (i, part.get("text", "")) for i, part in enumerate(content if isinstance(content, list) else [])
                if isinstance(part, dict) and part.get("type") == "text"])
            for block_index, text in blocks:
                hkey = "{}:{}".format(record.get("uuid"), block_index)
                index.add(hkey, text, line_of[p])
                index_entries += 1
                originals[hkey] = text
                changed_keys.append(hkey)
                relocated_keys.append(hkey)
    missing = [k for k in relocated_keys if index.body(k) is None]
    mismatch = [k for k in relocated_keys if k not in missing and index.body(k) != originals[k]]
    index.close()

    note_id = note_uuid or str(_uuid.uuid4())
    kept_head = records[first_kept]
    note_text = page_note_text(
        turns=turns,
        paged_records=len(paged_loaded),
        first_line=line_of[paged_loaded[0]] if paged_loaded else None,
        last_line=line_of[paged_loaded[-1]] if paged_loaded else None,
        pointer_name=pointer_name,
        archive_dir=archive_dir,
        pinned=[{
            "uuid": records[chain[i]].get("uuid"),
            "timestamp": records[chain[i]].get("timestamp"),
            "label": _turn_label(records[chain[i]]),
        } for i in kept_pins],
        facts=[f for f in (facts or []) if isinstance(f, str) and f.strip()],
    )
    note = {
        "parentUuid": None,
        "isSidechain": False,
        "type": "user",
        "message": {"role": "user", "content": note_text},
        "uuid": note_id,
        "timestamp": kept_head.get("timestamp"),
        PAGE_NOTE_MARK: 1,
    }
    for field_name in ("userType", "cwd", "sessionId", "version", "gitBranch", "entrypoint"):
        if field_name in kept_head:
            note[field_name] = kept_head[field_name]

    identities_before = identity_snapshot(records)
    old_parent = kept_head.get("parentUuid")
    new_parent: dict[int, str] = {}
    previous_uuid = note_id
    for segment in segments:
        new_parent[segment[0]] = previous_uuid
        previous_uuid = records[segment[-1]].get("uuid")
    declared_heads = {records[p].get("uuid") for p in new_parent}
    written = []
    for position, record in enumerate(records):
        if position == first_kept:
            written.append(note)
        if position in new_parent:
            record = dict(record)
            record["parentUuid"] = new_parent[position]
        written.append(record)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        for record in written:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    # Re-read what was written: the chain must end at the note, the loaded set
    # must be exactly note + kept, and every record except the declared one
    # must keep its identity.
    check = load_records(out)
    try:
        out_chain, out_orphans = main_chain(check)
        out_view = loader_visible_positions(check, out_chain, {o["position"] for o in out_orphans})
    except ChainError as error:
        report["loader_view_error_after"] = str(error)
        return CompactResult(False, "page-chain-broken-after", report)
    root = check[out_view.chain[0]] if out_view.chain else {}
    out_positions = {r["uuid"]: i for i, r in enumerate(check) if isinstance(r.get("uuid"), str) and r["uuid"]}
    out_loaded = set(out_view.chain) | set(_context_dependencies(check, out_positions, tuple(out_view.chain)))
    loaded_uuids_after = {check[p].get("uuid") for p in out_loaded}
    expected_uuids = {records[p].get("uuid") for p in kept_loaded} | {note_id}
    chars_after = sum(all_text(check[p]) + attachment_chars(check[p]) for p in out_loaded)
    tokens_after = estimate_tokens(chars_after, chars_per_token)
    identities_after = identity_snapshot([r for r in check if r.get("uuid") != note_id])
    declared = [
        (a, b) for a, b in zip(identities_before, identities_after) if a != b
    ]
    identity_ok = (
        len(identities_before) == len(identities_after)
        and all(a[0] in declared_heads and a[0] == b[0] and a[2:] == b[2:] for a, b in declared)
    )
    predicted_after = fixed + slope * tokens_after
    total = int(math.ceil(predicted_after))
    ceiling_met = predicted_after <= int(ceiling_tokens)
    report.update({
        "page_cut_turn_uuid": kept_head.get("uuid"),
        "page_cut_old_parent": old_parent,
        "page_note_uuid": note_id,
        "page_note_chars": len(note_text),
        "scratch_pad_facts": len([f for f in (facts or []) if isinstance(f, str) and f.strip()]),
        "paged_turns": len(turns),
        "paged_records": len(paged_loaded),
        "kept_records": len(kept_loaded),
        "loader_root_is_note": root.get("uuid") == note_id,
        "loaded_set_matches": loaded_uuids_after == expected_uuids,
        "text_chars_after": chars_after,
        "est_tokens_after": tokens_after,
        "total_reload_tokens": total,
        "predicted_reload_tokens": total,
        "calibrated_tokens_after": total,
        "calibrated_total_reload_tokens": total,
        "ceiling_met": ceiling_met,
        "ceiling_headroom_tokens": int(ceiling_tokens) - total,
        "ceiling_reason": None if ceiling_met else (
            "overhead-exceeds-ceiling" if fixed >= int(ceiling_tokens) else "tail-exceeds-ceiling"),
        "size_after_bytes": out.stat().st_size,
        "elided_blocks": len(paged_loaded),
        "index_entries": index_entries,
        "index_path": str(archive_dir),
        "pointer_stubs": 0,
        "pointers_verified": 0,
        "pointer_mismatch_count": 0,
        "human_words_changed": len(changed_keys),
        "human_words_changed_keys": sorted(set(changed_keys)),
        "human_blocks_relocated_keys": sorted(set(relocated_keys)),
        "human_relocation_missing": missing[:10],
        "human_relocation_mismatch": mismatch[:10],
        "identity_preserved": identity_ok,
        "identity_declared_changes": [list(a) + [b[1]] for a, b in declared][:20],
        "loader_view_recheck": "page-cut",
    })
    if not report["loader_root_is_note"] or not report["loaded_set_matches"]:
        return CompactResult(False, "page-loaded-set-wrong", report)
    if missing or mismatch:
        return CompactResult(False, "page-index-incomplete", report)
    if not identity_ok:
        return CompactResult(False, "page-identity-changed", report)
    if not ceiling_met and tokens_after >= tokens_before:
        return CompactResult(False, "ceiling-not-met", report)
    return CompactResult(True, None, report, out_path=out, index_path=archive_dir)


# --------------------------------------------------------------------------
# index fold: conversation stays, tool calls go, the whole session is indexed
# --------------------------------------------------------------------------
#
# Mètsàtron's brief (Telegram 13057, 4 Dec 2026), in his order:
#   - index the WHOLE session, not just what is in context;
#   - drop the tool calls; keep the conversation as much as it can;
#   - prioritise the pinned parts of the conversation;
#   - leave up to eight of the most recent turns, without the tool calls;
#   - fold the pins under pressure (oldest first);
#   - an index, not stubs.
#
# Mechanism.  Only CONVERSATION records are re-chained under one index note:
# a user record with words (his messages, channel messages, mail wakes), his
# voice transcripts (hook_additional_context attachments carrying "voice
# transcript"), and the agent's text replies.  Tool calls, tool output,
# thinking, other attachments and old summaries leave the chain.  Each kept
# record's parentUuid points at the previous kept record; every kept
# assistant text record of one turn gets one shared message.id so its replies
# resume as one assistant message and no tool_use sibling travels with it.
# Every source record stays in the file byte-exact apart from those two
# declared fields, and the whole session is archived and indexed first.

INDEX_NOTE_PREFIX = "[session index]"
DEFAULT_INDEX_RECENT_TURNS = 8


def _is_voice_attachment(record: dict) -> bool:
    payload = attachment_payload(record)
    if payload is None or payload.get("type") != "hook_additional_context":
        return False
    return "voice transcript" in json.dumps(payload, ensure_ascii=False).lower()


def is_conversation_record(record: dict) -> bool:
    """True for words a human or the agent wrote; False for tools and plumbing."""
    if record.get("isSidechain") or record.get("isCompactSummary") or record.get(PAGE_NOTE_MARK):
        return False
    if record.get("type") == "attachment":
        return _is_voice_attachment(record)
    if record.get("type") == "user":
        return is_page_turn_start(record)
    if record.get("type") == "assistant":
        parts = _content_parts(record)
        kinds = {part.get("type") for part in parts if isinstance(part, dict)}
        return bool(parts) and kinds == {"text"} and any(
            isinstance(part.get("text"), str) and part["text"].strip() for part in parts)
    return False


def index_note_text(*, turns_indexed: int, records_indexed: int, kept_turns: int, recent_turns: int,
                    pinned: list[dict], dropped_tool_records: int, oldest_kept: str | None,
                    pointer_name: str, archive_dir: Path, facts: list[str] | None,
                    recent_labels: list[dict]) -> str:
    lines = [
        INDEX_NOTE_PREFIX + " This session is indexed in full: {:,} turns, {:,} records, every word "
        "byte-exact in {}. Nothing was summarised or edited.".format(turns_indexed, records_indexed, pointer_name),
        "In context now: the conversation of {} turns (the {} most recent, pinned turns, and older "
        "conversation back to {}), without tool calls. {:,} tool-call and tool-output records left "
        "the context; they are in the index.".format(kept_turns, recent_turns, oldest_kept or "?",
                                                     dropped_tool_records),
        "Search and read anything, including tool output:",
        "  claude-compact-index --archive {} find \"<words>\"".format(archive_dir),
        "  claude-compact-index --archive {} show --key <turn key>".format(archive_dir),
        "Pin what must stay: claude-compact-pin pin --last | --find \"words\"; note facts: claude-compact-pin fact add \"...\"",
    ]
    if recent_labels:
        lines.append("Turns no longer in context, newest last (key, time, opening words):")
        for turn in recent_labels[-PAGE_NOTE_MAX_LABELS:]:
            lines.append("  {} {}: {}".format(turn["key"], turn.get("timestamp") or "?", turn["label"] or "(no words)"))
    if facts:
        kept_facts: list[str] = []
        budget = SCRATCH_PAD_MAX_CHARS
        for fact in reversed(facts):
            if len(fact) + 3 > budget:
                break
            kept_facts.append(fact)
            budget -= len(fact) + 3
        kept_facts.reverse()
        lines.append("Your scratch pad (facts you saved):")
        if len(kept_facts) < len(facts):
            lines.append("  ({} older facts did not fit; claude-compact-pin fact list shows all.)".format(
                len(facts) - len(kept_facts)))
        lines.extend("  - " + fact for fact in kept_facts)
    if pinned:
        lines.append("Pinned turns kept in context:")
        for pin in pinned:
            lines.append("  {} {}: {}".format(str(pin.get("uuid"))[:8], pin.get("timestamp") or "?",
                                              pin.get("label") or "(no words)"))
    return "\n".join(lines)


def index_fold(
    source: Path,
    out: Path,
    archive_dir: Path,
    *,
    ceiling_tokens: int = DEFAULT_CEILING_TOKENS,
    chars_per_token: float = DEFAULT_CHARS_PER_TOKEN,
    harness: dict | None = None,
    pointer_source: str | None = None,
    fixed_overhead_tokens: int | None = None,
    fill: float = DEFAULT_PAGE_FILL,
    recent_turns: int = DEFAULT_INDEX_RECENT_TURNS,
    note_uuid: str | None = None,
    pinned_uuids=None,
    facts: list[str] | None = None,
) -> CompactResult:
    """Fold a transcript COPY into ``out`` per the brief above (strategy "index")."""
    import uuid as _uuid

    source = Path(source).expanduser()
    out = Path(out).expanduser()
    archive_dir = Path(archive_dir).expanduser()
    harness_tokens = max(0, int(dict(harness or {}).get("harness_tokens") or 0))
    pointer_name = str(pointer_source) if pointer_source else str(source)
    facts = [f for f in (facts or []) if isinstance(f, str) and f.strip()]
    report: dict = {
        "schema": "dotcortex.offline-compact.v1", "strategy": "index", "source": str(source),
        "out": str(out), "archive": str(archive_dir), "ceiling_tokens": int(ceiling_tokens),
        "chars_per_token": float(chars_per_token), "tokenizer": tokenizer_label(chars_per_token),
        "pointer_source": pointer_name, "harness_tokens": harness_tokens,
        "selector": "index-fold", "decider_status": "not-used", "page_fill": float(fill),
    }
    if source.is_symlink() or not source.is_file():
        return CompactResult(False, "source-not-regular-file", report)
    if out == source:
        return CompactResult(False, "out-equals-source", report)
    if out.exists():
        return CompactResult(False, "out-exists", report)
    try:
        rows = load_records_with_lines(source)
    except (OSError, ValueError) as error:
        report["error"] = type(error).__name__
        return CompactResult(False, "source-unreadable", report)
    records = [record for _n, record in rows]
    line_of = [n for n, _r in rows]
    try:
        chain_before, orphans = main_chain(records)
        excluded = {item["position"] for item in orphans}
        view = loader_visible_positions(records, chain_before, excluded)
    except ChainError as error:
        report["chain_error"] = str(error)
        return CompactResult(False, "chain-broken-before", report)
    chain = list(view.chain)
    positions_by_uuid = {
        r["uuid"]: p for p, r in enumerate(records)
        if p not in excluded and isinstance(r.get("uuid"), str) and r["uuid"]
    }

    def loaded(chain_positions):
        deps = _context_dependencies(records, positions_by_uuid, tuple(chain_positions))
        return set(chain_positions) | set(deps)

    loaded_before = loaded(chain)
    chars_before = sum(all_text(records[p]) + attachment_chars(records[p]) for p in loaded_before)
    tokens_before = estimate_tokens(chars_before, chars_per_token)
    real_tokens, _basis = newest_usage_tokens(records, view.positions)
    fit_points, points_basis = usage_fit_points(records, chain_before, chars_per_token)
    fit = fit_reload_model(fit_points, harness_tokens, fixed_overhead_tokens)
    fixed = float(fit["fixed_overhead_tokens"])
    slope = float(fit["conversation_slope"])
    predicted_before = fixed + slope * tokens_before
    target = fixed + max(0.0, float(ceiling_tokens) - fixed) * max(0.05, min(1.0, float(fill)))
    report.update({
        "records": len(records), "chain_length": len(chain_before), "source_bytes": source.stat().st_size,
        "loader_visible_records": len(loaded_before), "text_chars_before": chars_before,
        "est_tokens_before": tokens_before, "real_context_tokens": real_tokens,
        "fixed_overhead_tokens": fixed, "conversation_slope": slope, "calibration_k": round(slope, 4),
        "calibration_basis": str(fit["fit_basis"]), "fit_points": int(fit["fit_points"]),
        "fit_points_basis": points_basis, "fit_residual_tokens": fit["fit_residual_tokens"],
        "predicted_reload_tokens_before": int(math.ceil(predicted_before)),
        "page_target_tokens": int(math.ceil(target)),
    })
    if predicted_before <= int(ceiling_tokens):
        report.update({"est_tokens_after": tokens_before, "total_reload_tokens": int(math.ceil(predicted_before)),
                       "calibrated_total_reload_tokens": int(math.ceil(predicted_before)),
                       "ceiling_met": True, "elided_blocks": 0, "index_entries": 0})
        return CompactResult(False, "no-elision-needed", report)

    # Turns over the loaded chain, after any spliced native-preserved block.
    spliced = {positions_by_uuid[u] for u in view.preserved_uuids if u in positions_by_uuid}
    if view.anchor_uuid in positions_by_uuid:
        spliced.add(positions_by_uuid[view.anchor_uuid])
    floor = max((i for i, p in enumerate(chain) if p in spliced), default=-1)
    starts = [i for i, p in enumerate(chain) if i > floor and is_page_turn_start(records[p])]
    if not starts:
        return CompactResult(False, "page-no-turn-boundary", report)
    turns = []
    for n, begin in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(chain)
        members = chain[begin:end]
        turns.append({"start": chain[begin], "members": members,
                      "conv": [p for p in members if is_conversation_record(records[p])]})
    note_allowance = 600 * PAGE_NOTE_MAX_LABELS // 4 + 2500 + min(
        SCRATCH_PAD_MAX_CHARS, sum(len(f) + 3 for f in facts))

    count = len(turns)
    last = count - 1
    # The newest turn stays whole ONLY while it is in flight: a tool call with
    # no result yet, or no closing reply from the agent.  A finished turn (the
    # normal state at an idle compaction) keeps its conversation like the rest.
    last_uses, last_results = set(), set()
    for q in turns[last]["members"]:
        for part in _content_parts(records[q]):
            if isinstance(part, dict) and part.get("type") == "tool_use":
                last_uses.add(part.get("id"))
            if isinstance(part, dict) and part.get("type") == "tool_result":
                last_results.add(part.get("tool_use_id"))
    tail_record = records[turns[last]["members"][-1]]
    # In flight = a tool call still waiting for its result, or no assistant
    # record at all since the prompt.  A turn closed by an ANSWERED tool call
    # is finished: Telegram and MailCortex seats end every turn on a reply
    # tool, with no closing text after it (Bunta's review, MUST FIX 1).
    last_in_flight = bool(last_uses - last_results) or not any(
        records[q].get("type") == "assistant" for q in turns[last]["members"])
    report["newest_turn_in_flight"] = last_in_flight
    # An in-flight newest turn keeps its conversation plus only its unanswered
    # TAIL: from the first record of the assistant message that holds an
    # unanswered tool call onward.  Its completed tool pairs fold like any
    # other turn's (Haiku, 4 Dec: an interrupted turn kept whole was 93.7k).
    in_flight_tail = []
    if last_in_flight:
        members = turns[last]["members"]
        unanswered = last_uses - last_results
        first_open = None
        for k, q in enumerate(members):
            if any(isinstance(part, dict) and part.get("type") == "tool_use" and part.get("id") in unanswered
                   for part in _content_parts(records[q])):
                first_open = k
                break
        if first_open is None:
            in_flight_tail = list(members)
        else:
            open_id = (records[members[first_open]].get("message") or {}).get("id")
            start = first_open
            while start > 0 and open_id and (records[members[start - 1]].get("message") or {}).get("id") == open_id:
                start -= 1
            in_flight_tail = members[start:]
    report["in_flight_tail_records"] = len(in_flight_tail)
    # A FINISHED turn with no closing text (a reply-tool seat) keeps its
    # closing answered tool exchange, so the resumed chain ends on the agent's
    # reply, never on a bare prompt (Bunta's review, MUST FIX 1).
    if not last_in_flight and not any(
            records[q].get("type") == "assistant" and is_conversation_record(records[q])
            for q in turns[last]["members"]):
        members = turns[last]["members"]
        k = max((k for k, q in enumerate(members) if records[q].get("type") == "assistant"), default=None)
        if k is not None:
            closing_id = (records[members[k]].get("message") or {}).get("id")
            start = k
            while start > 0 and closing_id and (records[members[start - 1]].get("message") or {}).get("id") == closing_id:
                start -= 1
            in_flight_tail = members[start:]
    # A parallel call can leave its result on a side branch the loader is not
    # proven to read.  Such a call is dropped from the kept tail (it stays in
    # the index) so the page never carries a call without its answer.
    elsewhere = {
        part.get("tool_use_id") for r in records if r.get("type") == "user"
        for part in _content_parts(r) if isinstance(part, dict) and part.get("type") == "tool_result"
    }
    stranded = (last_uses - last_results) & elsewhere

    def call_ids(q):
        return {part.get("id") for part in _content_parts(records[q])
                if isinstance(part, dict) and part.get("type") == "tool_use"}

    bad_messages = {(records[q].get("message") or {}).get("id") for q in in_flight_tail if call_ids(q) & stranded}
    report["stranded_calls_dropped"] = 0
    if bad_messages:
        gone = [q for q in in_flight_tail if (records[q].get("message") or {}).get("id") in bad_messages]
        gone_ids = set().union(*(call_ids(q) for q in gone))
        gone += [q for q in in_flight_tail if any(
            isinstance(part, dict) and part.get("type") == "tool_result" and part.get("tool_use_id") in gone_ids
            for part in _content_parts(records[q]))]
        in_flight_tail = [q for q in in_flight_tail if q not in set(gone)]
        # Siblings of a stranded call leave with it, so count what left.
        report["stranded_calls_dropped"] = len(gone_ids)
    keep_last_tail = bool(in_flight_tail)
    report["closing_tail_records"] = 0 if last_in_flight else len(in_flight_tail)

    in_flight_keep = set(in_flight_tail) | set(turns[last]["conv"]) if keep_last_tail else set()
    # A stored system-prompt snapshot is not history: on resume the CLI reuses it
    # and ignores what the launcher passes, so a fold that keeps one keeps the old
    # instructions and memory.  Every one leaves the OUTPUT (the source keeps them
    # all), attached or not.  The only ones retained are those the active native
    # boundary names, because a missing named uuid is fatal on resume (D1a).
    stored = {p for p, r in enumerate(records)
              if (attachment_payload(r) or {}).get("type") == "prompt_snapshot"
              and isinstance(r.get("uuid"), str) and r["uuid"]}
    snapshots = {p for p in stored if records[p]["uuid"] not in view.native_uuids}
    snapshot_parent = {records[p]["uuid"]: records[p].get("parentUuid") for p in snapshots}
    report["snapshot_records_removed"] = len(snapshots)
    report["snapshot_records_retained"] = len(stored - snapshots)

    def turn_records(i):
        if i == last and keep_last_tail:
            return [q for q in turns[i]["members"] if q in in_flight_keep and q not in snapshots]
        return turns[i]["conv"]

    def cost(turn_indexes) -> float:
        chars = sum(all_text(records[p]) + attachment_chars(records[p])
                    for i in turn_indexes for p in turn_records(i))
        return fixed + slope * estimate_tokens(chars + note_allowance, chars_per_token)

    # Priority, highest first (R-0075, 30 Nov; Telegram 13057, 4 Dec): the
    # newest turn always; pinned turns, newest pin first (a pin is preferred
    # over a newer unpinned turn, and under pressure the OLDEST pin folds
    # first); the rest of the eight most recent turns, newest first; then older
    # conversation, newest first, while it fits.
    chosen = {last}
    wanted = {str(u) for u in (pinned_uuids or ()) if isinstance(u, str) and u}
    pinned_idx = [i for i in range(count) if i != last and records[turns[i]["start"]].get("uuid") in wanted]
    report["pins_requested"] = len(wanted)
    report["pins_unknown"] = sorted(wanted - {records[t["start"]].get("uuid") for t in turns})[:10]
    kept_pins = []
    for i in sorted(pinned_idx, reverse=True):
        if cost(chosen | {i}) <= target:
            chosen.add(i)
            kept_pins.append(i)
    report["pins_kept"] = len(kept_pins)
    report["pins_dropped_no_room"] = len(pinned_idx) - len(kept_pins)
    window = list(range(max(0, count - max(1, int(recent_turns))), count))
    for i in reversed(window):
        if i in chosen:
            continue
        if cost(chosen | {i}) > target:
            break
        chosen.add(i)
    recent = [i for i in window if i in chosen]
    for i in range(min(window) - 1, -1, -1):
        if i in chosen:
            continue
        if cost(chosen | {i}) > target:
            break
        chosen.add(i)
    kept_turn_indexes = sorted(chosen)
    # The NEWEST turn stays whole, tool calls included: it may still be in
    # flight, and the resume tip is its last record.  Every other kept turn
    # keeps its conversation only.
    kept = [p for i in kept_turn_indexes for p in turn_records(i)]
    if not kept:
        return CompactResult(False, "page-no-turn-boundary", report)

    # Index the WHOLE session file: every context record, grouped into turns in
    # file order, plus every human block that leaves the context under the
    # gate's own key, before anything is written.
    index = ElisionIndex(archive_dir)
    file_starts = [p for p, r in enumerate(records) if is_page_turn_start(r)]
    if not file_starts or file_starts[0] != 0:
        file_starts = [0] + file_starts
    turns_indexed = records_indexed = index_entries = 0
    key_of_start = {}
    for n, begin in enumerate(file_starts):
        end = file_starts[n + 1] if n + 1 < len(file_starts) else len(records)
        members = [p for p in range(begin, end) if records[p].get("type") in ("user", "assistant", "attachment")]
        if not members:
            continue
        head = records[begin]
        key = "turn-{}".format(str(head.get("uuid") or begin)[:8])
        index.add(key, _turn_body(records, members), line_of[begin])
        key_of_start[begin] = key
        turns_indexed += 1
        records_indexed += len(members)
        index_entries += 1
    kept_set = set(kept)
    dropped_loaded = sorted(loaded_before - kept_set)
    changed_keys, originals = [], {}
    for p in dropped_loaded:
        record = records[p]
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        blocks = ([(-1, content)] if isinstance(content, str) else [
            (i, part.get("text", "")) for i, part in enumerate(content if isinstance(content, list) else [])
            if isinstance(part, dict) and part.get("type") == "text"])
        for block_index, text in blocks:
            hkey = "{}:{}".format(record.get("uuid"), block_index)
            index.add(hkey, text, line_of[p])
            index_entries += 1
            originals[hkey] = text
            changed_keys.append(hkey)
    missing = [k for k in changed_keys if index.body(k) is None]
    mismatch = [k for k in changed_keys if k not in missing and index.body(k) != originals[k]]
    index.close()

    dropped_turn_labels = []
    for i in range(count):
        if i in chosen:
            continue
        head = records[turns[i]["start"]]
        start_pos = turns[i]["start"]
        dropped_turn_labels.append({"key": key_of_start.get(start_pos, "turn-{}".format(str(head.get("uuid"))[:8])),
                                    "timestamp": head.get("timestamp"), "label": _turn_label(head)})
    dropped_tool_records = sum(1 for p in dropped_loaded if not is_conversation_record(records[p]))
    note_id = note_uuid or str(_uuid.uuid4())
    first = records[kept[0]]
    note_text = index_note_text(
        turns_indexed=turns_indexed, records_indexed=records_indexed, kept_turns=len(kept_turn_indexes),
        recent_turns=len(recent), pinned=[{"uuid": records[turns[i]["start"]].get("uuid"),
                                           "timestamp": records[turns[i]["start"]].get("timestamp"),
                                           "label": _turn_label(records[turns[i]["start"]])} for i in sorted(kept_pins)],
        dropped_tool_records=dropped_tool_records, oldest_kept=first.get("timestamp"),
        pointer_name=pointer_name, archive_dir=archive_dir, facts=facts, recent_labels=dropped_turn_labels)
    note = {"parentUuid": None, "isSidechain": False, "type": "user",
            "message": {"role": "user", "content": note_text}, "uuid": note_id,
            "timestamp": first.get("timestamp"), PAGE_NOTE_MARK: 1}
    for field_name in ("userType", "cwd", "sessionId", "version", "gitBranch", "entrypoint"):
        if field_name in first:
            note[field_name] = first[field_name]

    # Re-chain the kept records; one message.id per turn for the agent's text.
    turn_of = {p: i for i in kept_turn_indexes for p in turns[i]["conv"]}
    whole_last = set(in_flight_tail) if keep_last_tail else set()
    new_parent, new_message_id = {}, {}
    previous = note_id
    for p in kept:
        if records[p].get("parentUuid") != previous:
            new_parent[p] = previous
        # message.id is NEVER rewritten: Claude Code sends the last assistant
        # id back as diagnostics.previous_message_id and the API rejects any
        # id it did not issue (Auryn, 4 Dec 09:2x).  A real resume proved the
        # loader does not pull tool_use siblings in by message.id from off
        # the chain, so the original ids are kept.
        previous = records[p].get("uuid")
    identities_before = identity_snapshot([r for p, r in enumerate(records) if p not in snapshots])
    written, reattached = [], set()
    for p, record in enumerate(records):
        if p == kept[0]:
            written.append(note)
        if p in snapshots:
            continue
        orphaned = [k for k in ("parentUuid", "logicalParentUuid", "leafUuid")
                    if record.get(k) in snapshot_parent]
        if p in new_parent or p in new_message_id or orphaned:
            record = json.loads(json.dumps(record))
            if p in new_parent:
                record["parentUuid"] = new_parent[p]
            if p in new_message_id and isinstance(record.get("message"), dict):
                record["message"]["id"] = new_message_id[p]
            # A record that hung off a removed snapshot moves to its parent.
            for k in orphaned:
                while record.get(k) in snapshot_parent:
                    record[k] = snapshot_parent[record[k]]
                    if k == "parentUuid":
                        reattached.add(record.get("uuid"))
        written.append(record)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        for record in written:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    check = load_records(out)
    try:
        out_chain, out_orphans = main_chain(check)
        out_view = loader_visible_positions(check, out_chain, {o["position"] for o in out_orphans})
    except ChainError as error:
        report["loader_view_error_after"] = str(error)
        return CompactResult(False, "page-chain-broken-after", report)
    # What the loader really reads (proved by a captured resume request, 4 Dec):
    # the chain and the attachment/system records hanging off it.  Message-id
    # siblings off the chain are NOT loaded, and neither is counted any
    # tool_result that sits OFF the chain: a result must be on the chain to
    # answer its call (Bunta's review, MUST PROVE 3, closed strictly: unproven
    # loader behaviour is never assumed, so tool_pairs_intact fails closed).
    on_chain = set(out_view.chain)
    chain_uuids = {check[p].get("uuid") for p in on_chain}
    chain_tool_ids = set()
    for p in on_chain:
        for part in _content_parts(check[p]):
            if isinstance(part, dict) and part.get("type") == "tool_use":
                chain_tool_ids.add(part.get("id"))
    out_loaded = set(on_chain)
    for p, r in enumerate(check):
        if p in on_chain:
            continue
        if r.get("type") in ("attachment", "system") and r.get("parentUuid") in chain_uuids:
            out_loaded.add(p)
    loaded_uuids = {check[p].get("uuid") for p in out_loaded}
    expected = {records[p].get("uuid") for p in kept} | {note_id}
    # Small system/attachment records hanging off a kept record load with it
    # (turn durations, hook receipts); no MESSAGE may load beyond the kept set.
    last_turn_deps = {records[q].get("uuid") for q in _context_dependencies(
        records, positions_by_uuid, tuple(turns[last]["members"]))} if keep_last_tail else set()
    extra_messages = [check[p].get("uuid") for p in out_loaded
                      if check[p].get("uuid") not in expected | last_turn_deps
                      and check[p].get("type") in ("user", "assistant")]
    source_unanswered = set()
    src_uses, src_results = set(), set()
    for p in loaded_before:
        for part in _content_parts(records[p]):
            if isinstance(part, dict) and part.get("type") == "tool_use":
                src_uses.add(part.get("id"))
            if isinstance(part, dict) and part.get("type") == "tool_result":
                src_results.add(part.get("tool_use_id"))
    source_unanswered = src_uses - src_results
    uses, results = set(), set()
    for p in out_loaded:
        for part in _content_parts(check[p]):
            if isinstance(part, dict) and part.get("type") == "tool_use":
                uses.add(part.get("id"))
            if isinstance(part, dict) and part.get("type") == "tool_result":
                results.add(part.get("tool_use_id"))
    chars_after = sum(all_text(check[p]) + attachment_chars(check[p]) for p in out_loaded)
    tokens_after = estimate_tokens(chars_after, chars_per_token)
    identities_after = identity_snapshot([r for r in check if r.get("uuid") != note_id])
    declared_heads = {records[p].get("uuid") for p in new_parent} | reattached
    declared = [(a, b) for a, b in zip(identities_before, identities_after) if a != b]
    identity_ok = len(identities_before) == len(identities_after) and all(
        a[0] in declared_heads and a[0] == b[0] and a[2:] == b[2:] for a, b in declared)
    predicted_after = fixed + slope * tokens_after
    total = int(math.ceil(predicted_after))
    ceiling_met = predicted_after <= int(ceiling_tokens)
    root = check[out_view.chain[0]] if out_view.chain else {}
    report.update({
        "page_note_uuid": note_id, "page_note_chars": len(note_text), "page_cut_turn_uuid": first.get("uuid"),
        "turns_in_session_indexed": turns_indexed, "records_indexed": records_indexed,
        "turns_on_chain": count, "kept_turns": len(kept_turn_indexes), "recent_turns_kept": len(recent),
        "kept_records": len(kept), "paged_turns": count - len(kept_turn_indexes),
        "paged_records": len(dropped_loaded), "dropped_tool_records": dropped_tool_records,
        "scratch_pad_facts": len(facts), "loader_root_is_note": root.get("uuid") == note_id,
        "loaded_set_matches": expected <= loaded_uuids and not extra_messages,
        "extra_loaded_messages": extra_messages[:5],
        "tool_pairs_intact": not (results - uses) and (uses - results) <= source_unanswered,
        "text_chars_after": chars_after,
        "est_tokens_after": tokens_after, "total_reload_tokens": total, "predicted_reload_tokens": total,
        "calibrated_tokens_after": total, "calibrated_total_reload_tokens": total,
        "ceiling_met": ceiling_met, "ceiling_headroom_tokens": int(ceiling_tokens) - total,
        "ceiling_reason": None if ceiling_met else (
            "overhead-exceeds-ceiling" if fixed >= int(ceiling_tokens) else "tail-exceeds-ceiling"),
        "size_after_bytes": out.stat().st_size, "elided_blocks": len(dropped_loaded),
        "index_entries": index_entries, "index_path": str(archive_dir),
        "pointer_stubs": 0, "pointers_verified": 0, "pointer_mismatch_count": 0,
        "human_words_changed": len(changed_keys), "human_words_changed_keys": sorted(set(changed_keys)),
        "human_blocks_relocated_keys": sorted(set(changed_keys)),
        "human_relocation_missing": missing[:10], "human_relocation_mismatch": mismatch[:10],
        "identity_preserved": identity_ok,
        "identity_declared_changes": len(declared), "message_ids_rewritten": len(new_message_id),
        "loader_view_recheck": "index-fold",
    })
    if not report["loader_root_is_note"] or not report["loaded_set_matches"]:
        return CompactResult(False, "page-loaded-set-wrong", report)
    if not report["tool_pairs_intact"]:
        return CompactResult(False, "page-splits-tool-pair", report)
    if missing or mismatch:
        return CompactResult(False, "page-index-incomplete", report)
    if not identity_ok:
        return CompactResult(False, "page-identity-changed", report)
    if not ceiling_met and tokens_after >= tokens_before:
        return CompactResult(False, "ceiling-not-met", report)
    return CompactResult(True, None, report, out_path=out, index_path=archive_dir)


# --------------------------------------------------------------------------
# installation
# --------------------------------------------------------------------------


def rewrite_session_id(records: list[dict], session_id: str) -> list[dict]:
    for record in records:
        if "sessionId" in record:
            record["sessionId"] = session_id
    return records


def _archive_reload_usage(records: list[dict]) -> int:
    """Keep historical receipts without restoring them as the new input meter.

    No values are invented: original usage objects move intact to an archive
    field on the same record. Content, signatures and graph edges stay intact.
    A conflicting archive refuses the derived copy rather than losing evidence.
    """
    changed = 0
    for record in records:
        message = record.get("message")
        if not isinstance(message, dict) or "usage" not in message:
            continue
        receipt = message["usage"]
        if ("_offline_compaction_usage" in record
                and record["_offline_compaction_usage"] != receipt):
            raise ValueError("conflicting archived usage receipt")
        record["_offline_compaction_usage"] = message.pop("usage")
        changed += 1
    return changed


def archive_session_usage(derived: Path) -> int:
    """Finalize an unlaunched derived copy AFTER all late tails were adopted.

    Never call this on the live source. Existing source/archive accounting is
    untouched; a repeated finalization without new receipts does not write.
    """
    derived = Path(derived)
    if derived.is_symlink() or not derived.is_file():
        raise ValueError("usage finalization requires a regular derived file")
    records = load_records(derived)
    changed = _archive_reload_usage(records)
    if not changed:
        return 0
    fd, name = tempfile.mkstemp(prefix="." + derived.stem + ".usage-", dir=derived.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, derived)
    finally:
        if temporary.exists():
            temporary.unlink()
    return changed


def install_as_session(compacted: Path, project_dir: Path, session_id: str) -> Path:
    """Install a compacted copy as a new session file in the project slug dir.

    Records keep their uuid/parentUuid and content. Historical usage receipts
    move intact to ``_offline_compaction_usage`` so the CLI does not restore
    the old full-context meter. ``sessionId`` is rewritten for the new id.
    The file is 0600 and installed
    atomically; an existing session file is never overwritten.
    """
    if not isinstance(session_id, str) or not UUID4_RE.fullmatch(session_id):
        raise ValueError("session id must be a canonical uuid4: {!r}".format(session_id))

    project_dir = Path(project_dir).expanduser()
    if not project_dir.is_dir():
        raise FileNotFoundError("project directory does not exist: {}".format(project_dir))
    target = project_dir / "{}.jsonl".format(session_id)
    if target.exists():
        raise FileExistsError("refusing to overwrite an existing session: {}".format(target))

    records = load_records(compacted)
    _archive_reload_usage(records)
    records = rewrite_session_id(records, session_id)
    temporary = project_dir / ".{}.jsonl.tmp".format(session_id)
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        os.chmod(target, 0o600)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    return target


# --------------------------------------------------------------------------
# a busy seat's pass completes (R-0070, round 15)
# --------------------------------------------------------------------------


def appended_tail_records(copy_path: Path, source: Path) -> tuple[list[dict] | None, str | None]:
    """The complete records a source gained by APPEND since the copy was taken.

    R-0070 (round 15, Bunta's seats): a mail-woken seat writes new records
    while the local pass runs, so the source's sha256 changes mid-pass and every
    pass was thrown away.  The change is benign exactly when the copy is still a
    byte-exact PREFIX of the source: then the pass can be re-applied by carrying
    the new tail unchanged.

    Returns (records, reason).  ``records`` is None when the change is NOT
    append-only (the prefix bytes differ) -- the caller must abandon.  A
    trailing incomplete line is not a record yet and is ignored; the source
    still holds it.
    """
    copy_bytes = Path(copy_path).read_bytes()
    source_bytes = Path(source).read_bytes()
    if len(source_bytes) < len(copy_bytes) or not source_bytes.startswith(copy_bytes):
        return None, "source-prefix-differs"
    suffix = source_bytes[len(copy_bytes):]
    if not suffix:
        return [], "source-unchanged"
    if not suffix.endswith(b"\n"):
        cut = suffix.rfind(b"\n")
        if cut < 0:
            return [], "incomplete-tail-record"
        suffix = suffix[: cut + 1]
    records: list[dict] = []
    for line in suffix.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            return None, "tail-not-jsonl"
        if not isinstance(value, dict):
            return None, "tail-not-jsonl"
        records.append(value)
    return records, None


def extend_compacted_with_appended_tail(
    compacted: Path, copy_path: Path, source: Path,
) -> dict:
    """Re-apply a finished cut to records APPENDED after the copy (R-0070).

    The compacted file keeps every record it had: the new tail is appended
    verbatim, oldest first.  Every tail record attached to the copy's last
    uuid is rewired to the compacted chain's tail; links between tail records
    are left alone, so parallel tool records remain parallel.  UUID-less
    non-message records are carried too.  The result is re-read and the chain,
    parent resolution, identity of the compacted prefix and uuid uniqueness
    are verified before this returns ok; a broken result is reported, never
    shipped.

    Returns {"ok", "reason", "appended", "appended_uuids", "chain_length"}.
    A record already carried by the compacted file (a second call for the same
    pass) is skipped, not duplicated.
    """
    compacted = Path(compacted)
    report: dict = {
        "ok": False,
        "reason": None,
        "appended": 0,
        "appended_uuids": [],
        "chain_length": 0,
    }
    tail, reason = appended_tail_records(copy_path, source)
    if tail is None:
        report["reason"] = reason
        return report
    try:
        existing = load_records(compacted)
        copied = load_records(copy_path)
    except (OSError, ValueError) as error:
        report["reason"] = "compacted-unreadable:{}".format(type(error).__name__)
        return report
    existing_uuids = [
        record.get("uuid") for record in existing
        if isinstance(record.get("uuid"), str) and record.get("uuid")
    ]
    existing_set = set(existing_uuids)
    if len(existing_uuids) != len(existing_set):
        report["reason"] = "compacted-duplicate-uuid"
        return report
    attachment_uuid = next(
        (
            record.get("uuid")
            for record in reversed(copied)
            if isinstance(record.get("uuid"), str) and record.get("uuid")
        ),
        None,
    )
    if attachment_uuid is None:
        report["reason"] = "copy-no-uuid"
        return report
    if attachment_uuid not in existing_set:
        report["reason"] = "attachment-not-in-compacted"
        return report
    try:
        existing_chain = parent_chain(existing)
    except ChainError as error:
        report["reason"] = "compacted-chain-unverifiable:{}".format(error)
        return report
    if not existing_chain:
        report["reason"] = "compacted-chain-empty"
        return report
    compacted_tail = existing_chain[0]

    tail_uuids = [
        record.get("uuid")
        for record in tail
        if isinstance(record.get("uuid"), str) and record.get("uuid")
    ]
    tail_uuid_set = set(tail_uuids)
    if len(tail_uuids) != len(tail_uuid_set):
        report["reason"] = "duplicate-tail-uuid"
        return report
    # A UUID from the immutable source copy cannot be a newly appended record.
    # Reject it before overlap matching can mistake a repeated prefix row for
    # an already-adopted tail and advance the supervisor's source fingerprint.
    copied_uuid_set = {
        record.get("uuid") for record in copied
        if isinstance(record.get("uuid"), str) and record.get("uuid")
    }
    if copied_uuid_set & tail_uuid_set:
        report["reason"] = "tail-uuid-reused-from-copy"
        return report
    # On a second invocation, the current chain tail is already in the
    # appended records.  Recover the original compacted-prefix tail from the
    # first adopted attachment record so the suffix comparison is idempotent.
    for record in tail:
        value = record.get("uuid")
        if (
            record.get("parentUuid") == attachment_uuid
            and isinstance(value, str)
            and value in existing_set
        ):
            adopted = next(item for item in existing if item.get("uuid") == value)
            parent = adopted.get("parentUuid")
            if isinstance(parent, str) and parent in existing_set:
                compacted_tail = parent
                break
    for record in tail:
        if "parentUuid" not in record:
            continue
        parent = record.get("parentUuid")
        if parent in (None, ""):
            continue
        if not isinstance(parent, str) or (
            parent != attachment_uuid and parent not in tail_uuid_set
        ):
            report["reason"] = "tail-parent-unresolved"
            return report

    # Normalize the copied tail to the installed session BEFORE suffix
    # comparison. Otherwise a safe retry compares old source ids with the new
    # installed id and falsely reports duplicate-uuid. Source records and all
    # non-session metadata remain untouched except the attachment-point rewire.
    tail_output = [dict(record) for record in tail]
    session_id = None
    for record in reversed(existing):
        value = record.get("sessionId")
        if isinstance(value, str) and value:
            session_id = value
            break
    if session_id:
        rewrite_session_id(tail_output, session_id)
    for record in tail_output:
        if record.get("parentUuid") == attachment_uuid:
            record["parentUuid"] = compacted_tail

    # A second call must not duplicate a uuid-less progress/system record.  An
    # exact suffix comparison handles those records as well as UUID-bearing
    # siblings, while also proving the carried prefix stayed in source order.
    already = 0
    for count in range(min(len(tail_output), len(existing)), 0, -1):
        if existing[-count:] == tail_output[:count]:
            # Equality alone cannot distinguish a new UUID-less progress row
            # from a prior identical observation. Require an already-adopted
            # tail-only UUID as a witness; ambiguous overlap must not silently
            # discard input or certify a new source fingerprint as adopted.
            if not any(
                record.get("uuid") in tail_uuid_set
                for record in tail_output[:count]
                if isinstance(record.get("uuid"), str) and record.get("uuid")
            ):
                report["reason"] = "ambiguous-uuidless-tail-overlap"
                return report
            already = count
            break
    pending = tail_output[already:]
    if not pending:
        report.update(
            {
                "ok": True,
                "reason": reason or "no-new-complete-records",
                "chain_length": len(existing_chain),
            }
        )
        return report
    pending_uuids = [record.get("uuid") for record in pending]
    pending_uuid_set = {
        value for value in pending_uuids if isinstance(value, str) and value
    }
    if existing_set & pending_uuid_set:
        report["reason"] = "duplicate-uuid"
        return report
    identities_before = identity_snapshot(existing)
    temporary = compacted.with_name("." + compacted.name + ".tail.tmp")
    try:
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for record in existing + pending:
                handle.write(json.dumps(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, compacted)
        os.chmod(compacted, 0o600)
    except OSError as error:
        try:
            temporary.unlink()
        except OSError:
            pass
        report["reason"] = "tail-write-failed:{}".format(type(error).__name__)
        return report
    # The identity checks are RE-RUN on what now sits on disk: the compacted
    # prefix must be byte-for-byte what it was, every uuid must appear once and
    # the chain must run from the new tail through the whole compacted file.
    try:
        written = load_records(compacted)
        written_chain = parent_chain(written)
    except (OSError, ValueError, ChainError) as error:
        report["reason"] = "tail-chain-unverifiable:{}".format(type(error).__name__)
        return report
    if identity_snapshot(written[: len(existing)]) != identities_before:
        report["reason"] = "compacted-prefix-changed"
        return report
    written_uuids = [
        record.get("uuid")
        for record in written
        if isinstance(record.get("uuid"), str) and record.get("uuid")
    ]
    if len(written_uuids) != len(set(written_uuids)):
        report["reason"] = "duplicate-uuid-after-write"
        return report
    if not written_chain or written_chain[-len(existing_chain):] != existing_chain:
        report["reason"] = "tail-chain-not-linked"
        return report
    if not tail_output or written[-len(tail_output):] != tail_output:
        report["reason"] = "tail-not-verbatim"
        return report
    written_uuid_set = set(written_uuids)
    for record in written[-len(tail_output):]:
        if "parentUuid" not in record:
            continue
        parent = record.get("parentUuid")
        if parent not in (None, "") and parent not in written_uuid_set:
            report["reason"] = "tail-parent-unresolved-after-write"
            return report
    if compacted_tail not in written_chain:
        report["reason"] = "tail-chain-mismatch"
        return report
    report.update(
        {
            "ok": True,
            "reason": None,
            "appended": len(pending),
            "appended_uuids": [
                value for value in pending_uuids
                if isinstance(value, str) and value
            ],
            "chain_length": len(written_chain),
        }
    )
    return report
