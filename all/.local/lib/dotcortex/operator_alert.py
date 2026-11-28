"""Operator alarm for claude-warm: a compaction that did not happen is announced."""
from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import urllib.parse
import urllib.request

TIMEOUT_SECONDS = 10

# Round 6 (test-alarm leak): fixture alarms from the test suites must never
# reach the operator's real Telegram.  When CLAUDE_WARM_TEST=1 is set, or the
# session id is one of the known test-fixture ids the suites use, alert()
# refuses to page: the alarm is ledgered locally only, no route is resolved
# and no request is made.  The suites that DO test the paging path use a
# session id outside this set and fake urlopen, so they stay testable.
TEST_MODE_ENV = "CLAUDE_WARM_TEST"
TEST_FIXTURE_SESSIONS = frozenset({
    "fixture-session",
    "observer-fixture-session",
    "replacement-session",
    "different-owner-session",
    "one-shot-session",
    "new-session",
    "123e4567-e89b-42d3-a456-426614174000",
    "123e4567-e89b-12d3-a456-426614174000",
})


def ledger_path() -> pathlib.Path:
    return pathlib.Path(os.environ.get(
        "CLAUDE_IDLE_ALERT_LEDGER",
        str(pathlib.Path.home() / ".local/state/claude-idle-compaction/operator-alerts.jsonl"),
    ))


def append(ledger: pathlib.Path, entry: dict) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")


def route() -> tuple[str, str] | None:
    """Return (bot token, operator chat) from the first Telegram state dir that has both.

    The seat's own TELEGRAM_STATE_DIR comes first, then CLAUDE_IDLE_ALERT_STATE_DIR.
    A dir counts only with a TELEGRAM_BOT_TOKEN in .env and exactly one allowFrom
    entry in access.json, so an alarm never goes to a guessed recipient."""
    for name in ("TELEGRAM_STATE_DIR", "CLAUDE_IDLE_ALERT_STATE_DIR"):
        raw = os.environ.get(name, "")
        if not raw:
            continue
        base = pathlib.Path(raw).expanduser()
        token = ""
        try:
            for line in (base / ".env").read_text(encoding="utf-8").splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip() == "TELEGRAM_BOT_TOKEN" and value.strip():
                    token = value.strip().strip('"').strip("'")
                    break
            allow = json.loads((base / "access.json").read_text(encoding="utf-8")).get("allowFrom")
        except (OSError, ValueError, AttributeError):
            continue
        if token and isinstance(allow, list) and len(allow) == 1 and str(allow[0]).strip():
            return token, str(allow[0]).strip()
    return None


def send(target: tuple[str, str], text: str, ledger: pathlib.Path, label: str, event: str) -> None:
    """Send one alarm and ledger the outcome; never raises."""
    token, chat = target
    outcome = "delivered"
    try:
        payload = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode("utf-8")
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=payload, method="POST"
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200 or json.loads(response.read()).get("ok") is not True:
                outcome = "rejected"
    except Exception as error:
        outcome = f"failed:{type(error).__name__}"
    try:
        append(ledger, {"timestamp": time.time(), "seat": label, "event": event, "delivery": outcome})
    except OSError:
        pass


def alert(owner: object, event: str, fields: dict) -> None:
    """Ledger one alarm; within one Stop, one alarm per reason is sent.

    Round 5 (D4a nit): alarms are deduped by reason WITHIN ONE STOP.  The
    sent-map is keyed by (Stop epoch, event|reason) and pruned to the current
    epoch, so a failure that repeats on every attempt alarms once per Stop,
    and the next Stop can alarm again.  There is no time window: dedupe is
    exactly one alarm per (Stop epoch, event|reason), so a seat that stays
    idle in one long Stop epoch with a recurring launch-time failure
    (channel-attach-failed, a settings-env conflict) alarms only ONCE for
    that whole epoch.

    Round 6 (test-alarm leak): with CLAUDE_WARM_TEST=1 set, or for a known
    test-fixture session id (TEST_FIXTURE_SESSIONS), the alarm refuses to
    page -- it is ledgered locally only ("test-suppressed"), no route is
    resolved and no request is made, so a test run can never reach the
    operator's real Telegram.
    """
    label = os.environ.get("CLAUDE_WARM_HERDR_AGENT", "") or "unnamed seat"
    reason = str(fields.get("reason", "") or "")
    key = f"{event}|{reason}"
    epoch = getattr(owner, "completed_turn_epoch", 0)
    sent = getattr(owner, "operator_alert_sent", None)
    if not isinstance(sent, dict):
        sent = {}
    sent = {
        name: stamp
        for name, stamp in sent.items()
        if isinstance(name, tuple) and len(name) == 2 and name[0] == epoch
    }
    setattr(owner, "operator_alert_sent", sent)
    sent_key = (epoch, key)
    stamp = time.time()
    repeat = sent_key in sent
    channel = str(getattr(owner, "channel", "") or "unknown")
    channel = channel if len(channel) <= 12 else channel[:8] + "…"
    session = getattr(owner, "session_id", None) or "unknown"
    detail = " ".join(f"{name}={value}" for name, value in sorted(fields.items()) if value not in (None, ""))
    text = (
        f"COMPACTION ALARM: {label}\n"
        f"event: {event}\n"
        f"{detail}\n"
        f"channel {channel}, session {session}\n"
        f"Nothing was compacted by this attempt."
    )
    ledger = ledger_path()
    append(ledger, {
        "timestamp": stamp,
        "seat": label,
        "channel": channel,
        "session": session,
        "event": event,
        "fields": {name: value for name, value in fields.items()
                   if value is None or isinstance(value, (str, int, float, bool))},
        "delivery": "suppressed-repeat" if repeat else "queued",
    })
    if repeat:
        return
    sent[sent_key] = stamp
    # Round 6 (test-alarm leak): refuse to page from a test run -- log locally
    # only, resolve no route, make no request.
    if os.environ.get(TEST_MODE_ENV, "").strip() == "1" or session in TEST_FIXTURE_SESSIONS:
        append(ledger, {
            "timestamp": stamp, "seat": label, "channel": channel, "session": session,
            "event": event, "delivery": "test-suppressed",
        })
        return
    target = route()
    if target is None:
        append(ledger, {"timestamp": stamp, "seat": label, "event": event, "delivery": "no-route"})
        return
    threading.Thread(target=send, args=(target, text, ledger, label, event), daemon=True).start()
