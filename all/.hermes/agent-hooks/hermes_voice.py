#!/usr/bin/env python3
"""Hermes post_llm_call pVox reply adapter (source-owned, portable).

This replaces the 2026-11-01 ``runpy`` shim.  That shim loaded
``__pycache__/hermes_voice.cpython-313.pyc`` and refused to run under any
other interpreter, so a production ``shell_hooks.run_once`` / gateway probe on
CPython 3.14 failed with::

    hermes_voice: compiled module is cpython-313 but this is 3.14

Contract: Hermes invokes this with one hook JSON payload on stdin.  It extracts
the assistant reply, applies the mute / speaker sentinels, and hands the text to
the canonical voice relay in a detached worker.  It never synthesises or plays
audio itself.

Payload fields it relies on (see ``agent/shell_hooks.py``):
  * ``session_id`` at the top level
  * ``extra.platform`` and ``extra.assistant_response`` inside ``extra``

Sentinels (zero-byte, existence only), under ``$HERMES_HOME``:
  * ``hermes-voice.off``     hard no-op
  * ``hermes-voice.speaker`` Lane B: the S24 phone speaker (canonical relay)

Mute ownership: only a mute this account owns may expire.  ``os.lstat`` (never
``stat``) decides: a symlink — including a dangling one — a non-regular file, a
file owned by another uid, or a non-empty file is *honoured* and is never
renamed.  An existing ``.expired-*`` archive target is never overwritten.

Mode: there is exactly one audio lane, the canonical relay behind the
``hermes-voice.speaker`` sentinel.  The pre-2026-11 bytecode hook also rendered
a Telegram voice bubble through the Bot API with a chat id from ``state.db``; no
documented native CLI reproduces that lane and inventing one is not permitted.
When the speaker sentinel is absent this adapter therefore REFUSES with
``telegram-bubble-unsupported`` on stderr and in the log, exits nonzero, and
routes nothing: unsolicited speaker audio is never substituted for a requested
bubble.

Honesty of the log line: ``RELAY-SUBMITTED`` records that the detached spawn was
handed the payload.  It is not a receipt of accepted playback; only the player's
own receipt can say a reply was heard.

This module is stdlib-only and imports nothing slow: the reply path must return
inside the 8s hook budget.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_MUTE_HOURS = float(os.environ.get("HERMES_VOICE_MAX_MUTE_HOURS", "6"))
STDIN_LIMIT = 4 * 1024 * 1024
RELAY_NAME = "claude-hook-voice-reply"
UNSUPPORTED_MODE = "telegram-bubble-unsupported"


def hermes_home() -> Path:
    """Profile-safe Hermes root: HERMES_HOME wins, HERMES_DIR is legacy."""
    override = os.environ.get("HERMES_HOME") or os.environ.get("HERMES_DIR")
    return Path(override).expanduser() if override else Path.home() / ".hermes"


def log(msg: str) -> None:
    path = hermes_home() / "audio_cache" / "hermes-voice" / "voice.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {msg}\n")
    except OSError:
        pass


def relay_path() -> Path:
    override = os.environ.get("HERMES_VOICE_RELAY")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "bin" / RELAY_NAME


def mute_expirable(off: Path, max_hours: float | None = None, euid: int | None = None) -> tuple[bool, str]:
    """Decide whether OFF is an owned, stale, empty regular-file mute.

    Returns ``(expirable, reason)``.  ``lstat`` is used so a symlink is seen as a
    symlink; anything that is not a zero-byte regular file owned by this
    effective uid is honoured and never touched.
    """
    limit = MAX_MUTE_HOURS if max_hours is None else max_hours
    owner = os.geteuid() if euid is None else euid
    try:
        info = os.lstat(off)
    except OSError:
        return False, "absent"
    if stat.S_ISLNK(info.st_mode):
        return False, "symlink"
    if not stat.S_ISREG(info.st_mode):
        return False, "not-regular-file"
    if info.st_uid != owner:
        return False, "foreign-owner"
    if info.st_size != 0:
        return False, "non-empty"
    age_h = (time.time() - info.st_mtime) / 3600.0
    reason = f"age={age_h:.1f}h"
    if age_h < limit:
        return False, reason
    return True, reason


def expire_stale_mute(off: Path) -> bool:
    """True only when an owned, stale, empty regular-file mute was archived."""
    expirable, reason = mute_expirable(off)
    if not expirable:
        return False
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(os.lstat(off).st_mtime))
    target = off.with_name(f"{off.name}.expired-{stamp}")
    if os.path.lexists(target):
        log(f"EXPIRED-SKIP archive-collision target={target.name}")
        return False
    try:
        os.replace(off, target)
    except OSError as exc:
        log(f"EXPIRED-FAIL {exc}")
        return False
    log(f"EXPIRED mute after {reason} (>{MAX_MUTE_HOURS:g}h) -> {target.name}")
    return True


def extract(payload: object) -> tuple[str, str]:
    """Return (platform, text) from the exact native hook payload shape."""
    if not isinstance(payload, dict):
        return "", ""
    extra = payload.get("extra")
    if not isinstance(extra, dict):
        extra = {}
    platform = extra.get("platform")
    text = extra.get("assistant_response")
    return (
        platform if isinstance(platform, str) else "",
        text if isinstance(text, str) else "",
    )


def _spool(data: bytes) -> Path:
    directory = hermes_home() / "audio_cache" / "hermes-voice"
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="reply-", suffix=".json", dir=str(directory))
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    return Path(name)


def route(text: str, relay: Path, lane: str, session: str) -> int:
    """Spawn the canonical relay detached; return immediately.

    A success here means the spawn was handed the payload (RELAY-SUBMITTED), not
    that the player accepted or played it.
    """
    env = os.environ.copy()
    env["CLAUDE_WARM_HERDR_AGENT"] = "hermes"
    body = json.dumps({"tool_input": {"text": text}}, ensure_ascii=False).encode("utf-8")
    spool = _spool(body)
    try:
        with spool.open("rb") as fh:
            subprocess.Popen(
                [str(relay)],
                stdin=fh,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
    except OSError as exc:
        log(f"ROUTE-FAIL lane={lane} relay={relay} {exc}")
        print(f"hermes_voice: relay spawn failed: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            spool.unlink()
        except OSError:
            pass
    log(f"RELAY-SUBMITTED lane={lane} seat=hermes chars={len(text)} session={session}")
    print("{}")
    return 0


def main(argv: list[str]) -> int:
    if "--self-check" in argv:
        print(json.dumps({
            "module": "hermes_voice",
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "portable": True,
        }))
        return 0

    raw = sys.stdin.buffer.read(STDIN_LIMIT)
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        log(f"SKIP malformed-json {exc.msg} bytes={len(raw)}")
        print("{}")
        return 0

    platform, text = extract(payload)
    session = str(payload.get("session_id") or "") if isinstance(payload, dict) else ""
    body = text.strip()

    home = hermes_home()
    off = home / "hermes-voice.off"
    speaker = home / "hermes-voice.speaker"

    # lexists: a dangling symlink is still a mute, never "absent".
    if os.path.lexists(off):
        if not expire_stale_mute(off):
            log(f"SKIP off session={session}")
            print("{}")
            return 0

    if not body:
        log(f"SKIP empty-or-missing-text platform={platform or '?'} session={session}")
        print("{}")
        return 0
    if body.upper() == "NO_REPLY":
        log(f"SKIP no-reply session={session}")
        print("{}")
        return 0
    if platform.lower() != "telegram":
        log(f"SKIP non-telegram platform={platform or 'missing'} session={session}")
        print("{}")
        return 0

    if not speaker.exists():
        log(
            f"REFUSE {UNSUPPORTED_MODE} lane=unsupported session={session} "
            "reason=hermes-voice.speaker absent; no bubble lane is invented"
        )
        print(
            f"hermes_voice: unsupported mode {UNSUPPORTED_MODE}: "
            f"{speaker} is absent; refusing to route audio",
            file=sys.stderr,
        )
        return 3

    relay = relay_path()
    if not relay.is_file() or not os.access(relay, os.X_OK):
        log(f"ROUTE-FAIL missing-relay {relay}")
        print(f"hermes_voice: relay missing or not executable at {relay}", file=sys.stderr)
        return 1

    return route(text, relay, "speaker", session)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
