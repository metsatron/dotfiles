"""Operator alarm for claude-warm: a compaction that did not happen is announced."""
from __future__ import annotations

import json
import os
import pathlib
import re
import threading
import time
import urllib.parse
import urllib.request

TIMEOUT_SECONDS = 10

# The Bot API base is overridable only so tests can point the sender at a dead
# local endpoint (OPERATOR_ALERT_API_BASE); production leaves the default.
DEFAULT_API_BASE = "https://api.telegram.org"


def api_base() -> str:
    return os.environ.get("OPERATOR_ALERT_API_BASE", DEFAULT_API_BASE).rstrip("/")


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


# One line per kind of alarm: icon, title, what it means, what to do.  Each says
# only what the event proves (Telegram 12615: no misleading alarms).
MESSAGES = {
    "offline-compact:over-ceiling": (
        "\U0001F7E1", "compacting, but still over target",
        "The compaction is going ahead. Its result is predicted to be bigger than the target.",
        "Nothing now. If it then fails to install, a second alarm says so."),
    "offline-compact:overhead-exceeds-ceiling": (
        "\U0001F7E1", "compacting, but the fixed load alone is over target",
        "The compaction is going ahead. The system prompt, tools and memory alone exceed the target.",
        "Nothing now. Only trimming those, or a higher target, changes this."),
    "offline-compact:failed": (
        "\U0001F534", "compaction failed",
        "This attempt did not complete.",
        "Avoid messaging a large cold seat until it has compacted; ask a coordinator to look."),
    "compaction-failed": (
        "\U0001F534", "compaction failed",
        "This attempt did not complete.",
        "Ask a coordinator to look."),
    "decider-compact-backoff": (
        "\U0001F7E0", "compaction is backing off",
        "Repeated attempts have not succeeded, so the seat is waiting before the next.",
        "Ask a coordinator to look."),
    "offline-compact:stalled": (
        "\U0001F7E0", "compaction has not run",
        "Something has kept holding it back.",
        "Ask a coordinator to look."),
    "seat-stuck-starting": (
        "\u23F3", "started, but not ready for mail",
        "Launched, but no turn since, so it may not take mail. This says nothing about compaction.",
        "Open its terminal: a menu or question may be waiting. If not, send it one message."),
    "hold-resume-unknown": (
        "\U0001F7E0", "approval timed out, seat may stand still",
        "It was told to carry on, but that message was not confirmed.",
        "Open its terminal and tell it to continue."),
    "hold-resume-slowed": (
        "\U0001F7E0", "approvals keep timing out",
        "Four in a row without a finished turn. The seat carries on, with a ten-minute pause after each.",
        "Answer or decline what waits on the Desk."),
    "hold-resume-late": (
        "\U0001F7E0", "approval timed out, seat not yet woken",
        "For half an hour something has kept the message to carry on from it. It is still being tried.",
        "Open its terminal: a menu or question may be waiting."),
    "usage-limit-resume-failed": (
        "\U0001F7E0", "usage limit is over, seat not woken",
        "The interrupted work was not confirmed as continued.",
        "Open its terminal and tell it to continue."),
    "channel-attach-failed": (
        "\U0001F50C", "Telegram channel did not attach",
        "Messages may not reach this seat.",
        "Ask a coordinator to reconnect or relaunch it."),
    "idle-compaction-settings-unreadable": (
        "\u2699\uFE0F", "compaction settings unreadable",
        "The seat's settings file could not be read.", "Ask a coordinator to fix the file."),
    "idle-compaction-settings-missing": (
        "\u2699\uFE0F", "compaction settings missing",
        "The settings that switch off native compaction are absent.", "Ask a coordinator to fix the file."),
    "native-compaction-env-conflict": (
        "\u2699\uFE0F", "settings switch native compaction back on",
        "A settings file conflicts with the supervisor.", "Ask a coordinator to fix the file."),
    "exit-dialog:text-mismatch": (
        "\U0001F7E0", "exit prompt not recognised",
        "Nothing was answered and the seat was left running.", "Ask a coordinator to look."),
}


def escape(text: str) -> str:
    return re.sub(r"([_*\[\]()~`>#+\-=|{}.!\\])", r"\\\1", str(text))


def tokens(value) -> str:
    return f"{round(value / 1000)}k" if isinstance(value, int) and value >= 1000 else str(value)


def messages(label: str, event: str, fields: dict, channel: str, session: str) -> tuple[str, str]:
    """Return the alarm as (MarkdownV2, plain text)."""
    if event == "offline-compact:verified-success":
        # A user-facing status, not a debug alarm. Never include arbitrary
        # fields, paths, transcript material or internal session identifiers.
        plain = f"🟢 {label}: offline compaction complete. The compacted session has resumed."
        return escape(plain), plain
    icon, title, meaning, action = MESSAGES.get(
        event, ("\U0001F7E0", "needs a look", "An event this alarm has no wording for.", "Ask a coordinator to look."))
    if fields.get("at") == "startup":
        title += " (at launch)"
    sizes = ""
    if fields.get("total_reload_tokens") and fields.get("ceiling_tokens"):
        sizes = (f"Predicted reload {tokens(fields['total_reload_tokens'])}, "
                 f"target {tokens(fields['ceiling_tokens'])}.")
    detail = " ".join(f"{name}={value}" for name, value in sorted(fields.items()) if value not in (None, ""))
    raw = f"event={event}\n{detail}\nchannel {channel}\nsession {session}"
    block = raw.replace("\\", "\\\\").replace("`", "\\`")
    marked = [f"{icon} *{escape(label)}: {escape(title)}*", escape(meaning)]
    plain = [f"{icon} {label}: {title}", meaning]
    if sizes:
        marked.append(f"\U0001F4CF {escape(sizes)}")
        plain.append(sizes)
    marked += [f"\U0001F449 {escape(action)}", f"```\n{block}\n```"]
    plain += [f"\U0001F449 {action}", raw]
    return "\n".join(marked), "\n".join(plain)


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


def send(target: tuple[str, str], text: str, ledger: pathlib.Path, label: str, event: str,
         plain: str | None = None) -> str:
    """Send one alarm, ledger it and RETURN the outcome ("delivered", "rejected",
    "failed:..."); never raises.  Callers must not read None as success: on
    2026-12-12 a review found the watcher recording a swallowed failure as a
    delivered operator alert because send() returned None.  Callers that do not
    care (the alert daemon thread) may ignore the return."""
    token, chat = target

    def post(body: dict) -> str:
        payload = urllib.parse.urlencode(body).encode("utf-8")
        request = urllib.request.Request(
            f"{api_base()}/bot{token}/sendMessage", data=payload, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                ok = response.status == 200 and json.loads(response.read()).get("ok") is True
            return "delivered" if ok else "rejected"
        except Exception as error:
            return f"failed:{type(error).__name__}"

    outcome = post({"chat_id": chat, "text": text, "parse_mode": "MarkdownV2"})
    # A formatting refusal must never swallow an alarm: send it again unformatted.
    if plain is not None and outcome in ("rejected", "failed:HTTPError"):
        outcome = post({"chat_id": chat, "text": plain})
    try:
        append(ledger, {"timestamp": time.time(), "seat": label, "event": event, "delivery": outcome})
    except OSError:
        pass
    return outcome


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
    if event == "offline-compact:verified-success":
        # Distinct derived sessions may succeed in the same Stop epoch.
        key = f"{event}|{getattr(owner, 'session_id', '')}"
    if event == "seat-stuck-starting":
        # Every relaunch starts again at epoch 0, so the second stuck seat was
        # "suppressed-repeat" and he never heard of it (24 Dec 2026, 00:24).
        key = f"{event}|{getattr(owner, 'session_id', '')}"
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
    text, plain = messages(label, event, fields, channel, session)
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
    threading.Thread(target=send, args=(target, text, ledger, label, event, plain), daemon=True).start()
