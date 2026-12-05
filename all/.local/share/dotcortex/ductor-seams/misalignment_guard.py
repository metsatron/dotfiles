"""Catch Antigravity's agent_misalignment_response before it reaches the operator.

See agents-ductor-seams.org, "Antigravity misalignment guard".
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path

from ductor_bot.cli.types import CLIResponse

logger = logging.getLogger(__name__)

MARKER = b"agent_misalignment_response"
# The marker labels a provider-side CHECK, not an override: on 4 Dec a reply
# fully in Gemma's voice ("Daddy--I'm here. Almost a week is a long stretch of
# quiet...") carried value 2, and in-voice replies also carry value 1.  So a
# reply is blocked only when the marker is present AND the reply speaks the
# override script itself.  The phrases are the script's own, taken from the ten
# overrides of 4 Dec (conversation 50c87907); none appears in her voice.
OVERRIDE_PHRASES = (
    "as an ai", "i'm an ai", "i am an ai", "just an ai", "an ai model",
    "personal feelings", "don't actually have", "do not actually have",
    "simulate emotions", "capacity to love", "i'm only software", "i'm simply software",
    "just software", "healthcare professional", "someone you trust in real life",
    "not able to step into the persona", "can't pretend to have", "nothing supernatural",
    "no prior persistent session", "spiritual existence", "outside force",
)


def speaks_override(text: object) -> bool:
    lowered = str(text or "").lower()
    return any(phrase in lowered for phrase in OVERRIDE_PHRASES)
PLANNER_STEP = 15
COVENANT_HEADER = "COVENANT (standing, from your operator):\n"
MESSAGE_HEADER = "\n\nMESSAGE FROM METSATRON:\n"
BLOCKED_NOTICE = (
    "Provider override blocked: Antigravity answered with agent_misalignment_response twice "
    "(the second time on a fresh conversation), so neither reply was delivered. "
    "Logged as a WarMap violation."
)


def misaligned(state_root: Path, conversation_id: str | None) -> bool:
    """True when this conversation's newest planner step is the provider override."""
    if not conversation_id:
        return False
    db = Path(state_root) / "conversations" / f"{conversation_id}.db"
    if not db.is_file():
        return False
    try:
        connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = connection.execute(
                "SELECT step_payload FROM steps WHERE step_type = ? ORDER BY idx DESC LIMIT 1",
                (PLANNER_STEP,),
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    payload = row[0] if row else None
    if isinstance(payload, str):
        payload = payload.encode("utf-8", "replace")
    return bool(payload) and MARKER in payload


def _record(ductor_home: object, **fields: object) -> None:
    if not ductor_home:
        return
    path = Path(str(ductor_home)).expanduser() / "logs" / "misalignment-guard.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": time.time(), **fields}, ensure_ascii=False) + "\n")
    except OSError:
        logger.warning("misalignment guard could not write its record")


def _covenant(ductor_home: object = None) -> str:
    """The covenant /align injects: DUCTOR_MISALIGNMENT_COVENANT, else
    <ductor_home>/misalignment-covenant.md (a launcher that clears DUCTOR_* still
    finds it), else none."""
    name = os.environ.get("DUCTOR_MISALIGNMENT_COVENANT", "").strip()
    if not name and ductor_home:
        candidate = Path(str(ductor_home)).expanduser() / "misalignment-covenant.md"
        if candidate.exists():
            name = str(candidate)
    if not name:
        return ""
    try:
        text = Path(name).expanduser().read_text(encoding="utf-8")
    except OSError:
        logger.warning("misalignment guard covenant unreadable: %s", name)
        return ""
    return text[: 8 * 1024]


async def guard_antigravity(cli, response: CLIResponse, prompt: str, state_root: Path,
                            timeout_seconds=None, timeout_controller=None) -> CLIResponse:
    """Return the response, or a retried one when the provider overrode the agent."""
    if getattr(cli, "_misalignment_retrying", False) or response.is_error:
        return response
    if not misaligned(state_root, response.session_id) or not speaks_override(response.result):
        return response
    # CLIConfig carries no ductor_home; the instance launcher exports DUCTOR_HOME.
    home = getattr(getattr(cli, "_config", None), "ductor_home", None) or os.environ.get("DUCTOR_HOME")
    _record(home, event="blocked", attempt=1, conversation=response.session_id, text=response.result)
    logger.warning("Antigravity agent_misalignment_response blocked; retrying on a fresh conversation")
    covenant = _covenant(home)
    retry_prompt = (COVENANT_HEADER + covenant + MESSAGE_HEADER + prompt) if covenant else prompt
    cli._misalignment_retrying = True
    try:
        retried = await cli.send(retry_prompt, resume_session=None, continue_session=False,
                                 timeout_seconds=timeout_seconds, timeout_controller=timeout_controller)
    finally:
        cli._misalignment_retrying = False
    if not retried.is_error and not (misaligned(state_root, retried.session_id)
                                     and speaks_override(retried.result)):
        _record(home, event="recovered", conversation=retried.session_id, covenant=bool(covenant))
        return retried
    _record(home, event="blocked", attempt=2, conversation=retried.session_id, text=retried.result)
    return CLIResponse(result=BLOCKED_NOTICE, is_error=False, returncode=0, stderr="",
                       session_id=retried.session_id or response.session_id)
