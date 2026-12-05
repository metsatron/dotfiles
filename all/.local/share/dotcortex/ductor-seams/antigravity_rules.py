"""Deliver Antigravity identity as workspace GEMINI.md, not pasted into the user turn.

See agents-ductor-seams.org, "Antigravity identity as workspace rules".
"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

BEGIN = "<!-- ductor:identity BEGIN (written before every Antigravity turn; edits here are overwritten) -->"
END = "<!-- ductor:identity END -->"


def _strip_block(text: str) -> str:
    if BEGIN in text and END in text and text.index(BEGIN) < text.index(END):
        head = text[: text.index(BEGIN)].rstrip()
        tail = text[text.index(END) + len(END):].lstrip()
        return (head + ("\n\n" + tail if tail else "")).strip()
    return text.strip()


def write_identity_rules(workspace: Path, identity: str) -> bool:
    """Put *identity* first in <workspace>/GEMINI.md; True when written."""
    target = Path(workspace) / "GEMINI.md"
    try:
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        body = BEGIN + "\n" + identity.strip() + "\n" + END
        rest = _strip_block(existing)
        content = body + ("\n\n" + rest if rest else "") + "\n"
        if existing == content:
            return True
        fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".GEMINI.")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        return True
    except OSError as error:
        logger.warning("could not write identity into %s: %s", target, error)
        return False


def compose_with_rules(cli, prompt: str) -> str:
    """The user's words alone when the identity is in GEMINI.md; the old paste otherwise."""
    config = cli._config
    identity = "\n\n".join(part for part in (config.system_prompt, config.append_system_prompt) if part)
    if not identity:
        return prompt
    if write_identity_rules(cli._working_dir, identity):
        return prompt
    parts = [config.system_prompt] if config.system_prompt else []
    parts.append(prompt)
    if config.append_system_prompt:
        parts.append(config.append_system_prompt)
    return "\n\n".join(parts)
