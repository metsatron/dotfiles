"""Child --settings verification and native-compaction env scan for claude-warm.

D3a (round 5, Bunta's review): a launcher that passes a --settings FILE is only
READ and VERIFIED -- on Honey that file is the root-owned hooks template, so a
merged copy in a seat-writable directory would let a seat drop its own Stop
guard.  The three required keys must be present and false in the file itself,
else the launch refuses with idle-compaction-settings-missing; the file is
never written and never copied.  Inline --settings JSON keeps the merge-in-place
behaviour.  D3c: a settings file's env block is applied by Claude after launch,
so any of the native-compaction env keys set to something other than "1" in a
settings file is a conflict and is reported by file and key only; managed
settings (/etc/claude-code/managed-settings.json) are scanned too.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time

# Verified in Claude Code 2.1.332: idleCompaction "Set to false to stop Claude
# Code from compacting ... while the session is idle", autoCompactEnabled is
# read by the auto-compact check, precomputeCompactionEnabled defaults true.
REQUIRED_CHILD_SETTINGS = {
    "idleCompaction": False,
    "autoCompactEnabled": False,
    "precomputeCompactionEnabled": False,
}

# A settings env block that sets any of these to anything other than "1" would
# re-enable a native compaction path over the offline engine (D3c).
ENV_CONFLICT_KEYS = (
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    "DISABLE_AUTO_COMPACT",
)

# Env overrides of HOME/cwd so a test never reads a real ~/.claude or cwd.
HOME_OVERRIDE_ENV = "CLAUDE_WARM_HOME_OVERRIDE"
CWD_OVERRIDE_ENV = "CLAUDE_WARM_CWD_OVERRIDE"

# Managed settings (/etc/claude-code/managed-settings.json) take the highest
# precedence in Claude Code, so the env-conflict scan covers them too (D3c nit,
# round 5).  The path is overridable for tests via CLAUDE_WARM_MANAGED_SETTINGS
# or the managed= keyword.
MANAGED_SETTINGS_ENV = "CLAUDE_WARM_MANAGED_SETTINGS"
DEFAULT_MANAGED_SETTINGS = pathlib.Path("/etc/claude-code/managed-settings.json")


def managed_settings_path() -> pathlib.Path:
    raw = os.environ.get(MANAGED_SETTINGS_ENV, "").strip()
    return pathlib.Path(raw).expanduser() if raw else DEFAULT_MANAGED_SETTINGS


class SettingsUnreadable(Exception):
    """A --settings source that cannot be read or parsed; the launch refuses."""

    def __init__(self, path: str, detail: str):
        super().__init__(f"{path}: {detail}")
        self.path = path
        self.detail = detail


class SettingsKeysMissing(Exception):
    """A --settings FILE lacks a required key set to false; the launch refuses."""

    def __init__(self, path: str, missing: list[str]):
        super().__init__(f"{path}: missing {','.join(missing)}")
        self.path = path
        self.missing = list(missing)


def missing_required_keys(data: dict) -> list[str]:
    """The required idle-compaction keys that are absent or not exactly false."""
    return [
        key
        for key, expected in REQUIRED_CHILD_SETTINGS.items()
        if key not in data or data[key] is not expected
    ]


def _env_block(data: dict, label: str) -> dict:
    """Return the env block (or {}); a non-dict env is unreadable, not a TypeError."""
    env = data.get("env")
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise SettingsUnreadable(label, "env-not-an-object")
    return env


def find_settings_flag(argv: list[str]) -> tuple[int | None, str | None]:
    """Return (index, value) of the first --settings VALUE / --settings=VALUE."""
    for index, token in enumerate(argv):
        if token == "--settings":
            return index, argv[index + 1] if index + 1 < len(argv) else ""
        if token.startswith("--settings="):
            return index, token[len("--settings="):]
    return None, None


def _parse_inline(value: str) -> dict:
    try:
        data = json.loads(value)
    except ValueError as error:
        raise SettingsUnreadable("--settings inline", f"invalid-json:{type(error).__name__}") from None
    if not isinstance(data, dict):
        raise SettingsUnreadable("--settings inline", "not an object")
    return data


def _read_json_file(path: pathlib.Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SettingsUnreadable(str(path), f"unreadable:{type(error).__name__}") from None
    try:
        data = json.loads(raw)
    except ValueError as error:
        raise SettingsUnreadable(str(path), f"invalid-json:{type(error).__name__}") from None
    if not isinstance(data, dict):
        raise SettingsUnreadable(str(path), "not an object")
    return data


def merge_settings_argv(argv: list[str]) -> list[str]:
    """Force the required compaction keys into the argv's --settings.

    No --settings: append ``--settings <json of the three keys>``.  Inline JSON
    (value starts with "{"): parse, set the three keys (overriding), re-serialise
    in place -- today's merge-in-place behaviour.  A file path: the file is only
    READ and VERIFIED -- it may be the root-owned hooks template, so it is NEVER
    written and NEVER copied into a seat-writable merged file (round 5, D3a):
    if any required key is missing or not false, SettingsKeysMissing refuses the
    launch and the argv keeps the original path.  An unreadable source (or a
    non-dict env block) raises SettingsUnreadable and the caller refuses to
    launch.
    """
    argv = list(argv)
    required = dict(REQUIRED_CHILD_SETTINGS)
    required["env"] = {"DISABLE_AUTO_COMPACT": "1", "DISABLE_COMPACT": "1"}
    index, value = find_settings_flag(argv)
    if index is None:
        argv.extend(["--settings", json.dumps(required, sort_keys=True)])
        return argv
    assert value is not None
    if value.startswith("{"):
        data = _parse_inline(value)
        data.update(REQUIRED_CHILD_SETTINGS)
        data["env"] = {**_env_block(data, "--settings inline"), **required["env"]}
        replacement = json.dumps(data, sort_keys=True)
    else:
        source = pathlib.Path(value).expanduser()
        data = _read_json_file(source)
        # A non-dict env is unreadable here too, not a bare TypeError.
        _env_block(data, str(source))
        missing = missing_required_keys(data)
        if missing:
            raise SettingsKeysMissing(str(source), missing)
        replacement = value  # verified in place; never copied or rewritten
    if argv[index] == "--settings":
        argv[index + 1] = replacement
    else:
        argv[index] = "--settings=" + replacement
    return argv


def _override_home() -> pathlib.Path:
    raw = os.environ.get(HOME_OVERRIDE_ENV, "").strip()
    return pathlib.Path(raw).expanduser() if raw else pathlib.Path.home()


def _override_cwd() -> pathlib.Path:
    raw = os.environ.get(CWD_OVERRIDE_ENV, "").strip()
    return pathlib.Path(raw).expanduser() if raw else pathlib.Path.cwd()


def settings_sources(argv: list[str], *, home=None, cwd=None, managed=None) -> list[tuple[str, object]]:
    """The (label, parsed-or-None) settings sources Claude would apply.

    The managed settings file (highest precedence), ~/.claude/settings.json,
    ~/.claude/settings.local.json, <cwd>/.claude/settings.json,
    <cwd>/.claude/settings.local.json, and the argv's own --settings source
    (inline JSON or file).  HOME/cwd can be overridden for tests via
    CLAUDE_WARM_HOME_OVERRIDE / CLAUDE_WARM_CWD_OVERRIDE; the managed path via
    CLAUDE_WARM_MANAGED_SETTINGS or managed=.  Unreadable sources are returned
    as None and skipped by the scan.
    """
    home = pathlib.Path(home) if home is not None else _override_home()
    cwd = pathlib.Path(cwd) if cwd is not None else _override_cwd()
    sources: list[tuple[str, object]] = []
    managed_path = pathlib.Path(managed) if managed is not None else managed_settings_path()
    try:
        sources.append((str(managed_path), _read_json_file(managed_path)))
    except SettingsUnreadable:
        sources.append((str(managed_path), None))
    for base in (home / ".claude", cwd / ".claude"):
        for name in ("settings.json", "settings.local.json"):
            path = base / name
            label = str(path)
            try:
                sources.append((label, _read_json_file(path)))
            except SettingsUnreadable:
                sources.append((label, None))
    index, value = find_settings_flag(list(argv))
    if index is not None and value:
        if value.startswith("{"):
            try:
                sources.append(("--settings inline", _parse_inline(value)))
            except SettingsUnreadable:
                sources.append(("--settings inline", None))
        else:
            path = pathlib.Path(value).expanduser()
            try:
                sources.append((str(path), _read_json_file(path)))
            except SettingsUnreadable:
                sources.append((str(path), None))
    return sources


def env_conflicts(argv: list[str], *, home=None, cwd=None, managed=None) -> list[dict]:
    """Settings env blocks that re-enable a native compaction knob (D3c).

    Returns [{"file": ..., "key": ...}] for every source -- including the
    managed settings file -- whose env block sets one of ENV_CONFLICT_KEYS to
    anything other than "1".  Values are never returned or logged -- only the
    file and the key.
    """
    conflicts: list[dict] = []
    for label, data in settings_sources(argv, home=home, cwd=cwd, managed=managed):
        if not isinstance(data, dict):
            continue
        env = data.get("env")
        if not isinstance(env, dict):
            continue
        for key in ENV_CONFLICT_KEYS:
            if key in env and str(env[key]) != "1":
                conflicts.append({"file": label, "key": key})
    return conflicts


# R-0449 (26 Dec 2026) supersedes Telegram 10690 / R-0299 / R-0419's earlier
# figure with 85 of 100 for the offline size trigger.  This is the single
# named figure: the whole-number token threshold, the state-file fraction
# and the guard-log message fraction all derive from it.
OFFLINE_SIZE_TRIGGER_PERCENT = 85


def size_trigger_fraction() -> float:
    """The reported trigger fraction (85 of 100), derived from the one figure."""
    return OFFLINE_SIZE_TRIGGER_PERCENT / 100


def size_trigger_tokens(window_tokens: int | None = None) -> int:
    """Operator ruling R-0449: 85 of 100 of the reported seat capacity.

    Unknown capacity stays unknown. A legacy absolute threshold cannot replace
    the percentage policy, and no model-name guess supplies missing telemetry.
    The whole-number calculation rounds upwards, as before.
    """
    if isinstance(window_tokens, bool) or not isinstance(window_tokens, int) or window_tokens <= 0:
        return 0
    return (window_tokens * OFFLINE_SIZE_TRIGGER_PERCENT + 99) // 100


def size_due(owner) -> bool:
    threshold = size_trigger_tokens(getattr(owner, "current_context_window_tokens", None))
    tokens = getattr(owner, "current_tokens", None)
    return bool(threshold and isinstance(tokens, int) and not isinstance(tokens, bool)
                and tokens >= threshold)


def _mailcortex_latch_settled_after_turn(owner, delivery) -> bool:
    """The existing later-completed-turn settlement of an unknown wake."""
    if not isinstance(delivery, dict):
        return False
    epoch = delivery.get("epoch")
    completed = getattr(owner, "completed_turn_epoch", None)
    last_input = getattr(owner, "last_local_input", None)
    stop = getattr(owner, "last_normal_stop", None)
    pty_still_owned = getattr(owner, "_pty_still_owned", None)
    return (type(epoch) is int and type(completed) is int and completed > epoch
            and stop is not None and (last_input is None or last_input <= stop)
            and not getattr(owner, "turn_open", False)
            and getattr(owner, "transcript_quiescence_deadline", None) is None
            and callable(pty_still_owned) and bool(pty_still_owned()))


def mailcortex_latch_vetoes_compaction(owner) -> bool:
    """True while the MailCortex input latch still vetoes compaction.

    A wake that failed with submit_attempted exactly False never sent anything
    to the child, so once a later turn has ended it no longer blocks arming.
    A wake that was sent (submit_attempted True/missing), or a delivery state
    that is not the failed unknown shape, keeps blocking as before.
    """
    if not getattr(owner, "mailcortex_input_dirty", False):
        return False
    delivery = getattr(owner, "mailcortex_delivery", None) or {}
    if (isinstance(delivery, dict) and delivery.get("status") == "unknown"
            and delivery.get("submit_attempted") is False
            and _mailcortex_latch_settled_after_turn(owner, delivery)):
        return False
    return True


def schedule_size_compaction(owner):
    """Shorten the existing timer at a genuine idle Stop; retain retry bounds.

    Round 7: the seat must be idle for compaction (Stop boundary + safety
    checks), not merely ``status == "idle"`` -- background activity alone does
    not block the size trigger either.  R-0299/R-0419 (figure R-0449: 85 of
    100): the size trigger and a Prompt-too-long record are checked at every
    safe end of turn; neither waits for the 55-minute cache window."""
    pending_full = getattr(owner, "_context_full_pending", None)
    if callable(pending_full):
        try:
            context_full = bool(pending_full())
        except Exception:
            context_full = False
    else:
        context_full = bool(getattr(owner, "context_full_pending", False))
    if context_full:
        ready = (getattr(owner, "enabled", False)
                 and seat_idle_for_compaction(owner)
                 and getattr(owner, "timer_kind", None) in (None, "compact")
                 and not getattr(owner, "compacting", False)
                 and not getattr(owner, "recovery_pending", False)
                 and not getattr(owner, "transcript_quiescence_deadline", None)
                 and not getattr(owner, "turn_open", False)
                 and not mailcortex_latch_vetoes_compaction(owner)
                 and not getattr(owner, "offline_compact_retry_count", 0))
    else:
        ready = bool(
            getattr(owner, "enabled", False) and getattr(owner, "dirty", False)
            and seat_idle_for_compaction(owner)
            and getattr(owner, "last_normal_stop", None)
            and getattr(owner, "completed_turn_epoch", 0) > 0
            and getattr(owner, "offline_size_attempt_epoch", None) != (owner.session_id, owner.completed_turn_epoch)
            and getattr(owner, "timer_kind", None) in (None, "compact")
            and not getattr(owner, "compacting", False)
            and not getattr(owner, "recovery_pending", False)
            and not getattr(owner, "transcript_quiescence_deadline", None)
            and not getattr(owner, "turn_open", False)
            and not mailcortex_latch_vetoes_compaction(owner)
            and not getattr(owner, "offline_compact_retry_count", 0))
    if not ready:
        return False
    blocker = getattr(owner, "_size_trigger_blocked", None)
    if callable(blocker):
        try:
            if blocker():
                return False
        except Exception:
            return False
    last_input = getattr(owner, "last_local_input", None)
    last_stop = getattr(owner, "last_normal_stop", None)
    typing_window = 5.0 if context_full else 60.0
    if (isinstance(last_input, (int, float)) and not isinstance(last_input, bool)
            and (last_stop is None or last_input > last_stop)
            and time.time() - float(last_input) < typing_window):
        return False
    # "idle is idle" (2026-12-11): the screen reader never gates arming.  A
    # draft, a Tip line, a banner or an unrecognised screen is not a refusal;
    # the supervisor captures a readable draft and types it back unsubmitted
    # after the relaunch instead.
    # Round 5 nit: the idle loop runs this every tick, so the snapshot READ is
    # cached per Stop epoch -- a read already valid for this epoch is reused
    # instead of rewriting supervisor state on every tick.  Round 6 (R5-1,
    # BLOCKING): the read is cached, never the DECISION -- on a cache hit
    # size_due is still evaluated on the stored current_tokens and window, so
    # a seat below the 85% trigger never arms.  A read that FAILED in this epoch is cached
    # as failed too (status_snapshot_error_epoch), so a failed read never
    # counts as a valid one.
    if not context_full:
        epoch = getattr(owner, "completed_turn_epoch", 0)
        if getattr(owner, "status_snapshot_error_epoch", None) == epoch:
            return False
        if getattr(owner, "status_snapshot_epoch", None) != epoch:
            _, error = owner._read_snapshot()
            if error:
                if error != "status-snapshot-before-stop":
                    owner.status_snapshot_error_epoch = epoch
                return False
            owner.status_snapshot_error_epoch = None
        if not size_due(owner):
            return False
    deadline = time.time() + 0.25
    if owner.timer_deadline is not None and owner.timer_deadline <= deadline:
        return False
    owner.timer_generation += 1
    owner.timer_deadline = deadline
    owner.timer_kind = "compact"
    if context_full:
        owner._guard_log("offline-compact:context-full-armed", deadline=deadline)
    else:
        owner._guard_log("offline-compact:size-armed", fraction=size_trigger_fraction(),
            window_tokens=owner.current_context_window_tokens,
            trigger_tokens=size_trigger_tokens(owner.current_context_window_tokens))
    owner._write_state()
    return True


def offline_compact_due(
    *,
    status: str,
    idle_age: float | None,
    cache_idle_seconds: float | None,
    usage_limited: bool,
    current_tokens: int | None = None,
    context_window_tokens: int | None = None,
    manual: bool = False,
) -> tuple[bool, str]:
    """Offline-only pressure at 85% (R-0449) reported capacity, plus cache/quota paths.

    Missing capacity suppresses only the pressure path. No absolute native or
    offline window is substituted; cache-boundary and quota preservation remain.

    Nothing but real idle, quota, size or a person starts a pass: there is no
    countdown that runs while the seat is in use (R-0093).

    ``manual`` (a person asked for the pass now) skips only the WAIT: the cache
    window and the size trigger are waits, not safety checks, so a manual pass
    runs on a warm cache.  The seat-active check above still refuses, and the
    supervisor's busy read -- an open turn or an unanswered tool in the main
    transcript -- runs before this function is reached (R-0070: never a
    background agent or shell).
    """
    if status == "active":
        return False, "seat-active"
    if usage_limited:
        return True, "usage-limited"
    if manual:
        return True, "manual"
    if idle_age is None or cache_idle_seconds is None:
        return True, "cache-unmeasured"
    if idle_age < cache_idle_seconds:
        trigger = size_trigger_tokens(context_window_tokens)
        if trigger > 0 and current_tokens is not None and current_tokens >= trigger:
            return True, "size-trigger"
        return False, "cache-warm"
    return True, "cache-cold"


def apply_child_settings(owner, argv: list[str]) -> list[str]:
    """D3a: verify/merge the argv's --settings, logging on owner.

    Raises SettingsUnreadable -- after logging ``idle-compaction-settings-
    unreadable`` on the owner -- when a --settings source cannot be read or
    parsed (including a non-dict env block), and SettingsKeysMissing -- after
    logging ``idle-compaction-settings-missing`` with the missing keys -- when
    a --settings FILE does not carry the three required keys set to false.
    Both events are in claude-warm's OPERATOR_ALERT_EVENTS; the caller then
    refuses to launch.  A --settings FILE is never copied or rewritten.
    """
    try:
        return merge_settings_argv(argv)
    except SettingsUnreadable as error:
        owner._guard_log(
            "idle-compaction-settings-unreadable",
            file=str(error.path)[:200],
            detail=str(error.detail)[:120],
        )
        raise
    except SettingsKeysMissing as error:
        owner._guard_log(
            "idle-compaction-settings-missing",
            file=str(error.path)[:200],
            missing=list(error.missing)[:10],
        )
        raise


def log_env_conflicts(owner, argv: list[str]) -> None:
    """D3c: log one ``native-compaction-env-conflict`` per conflicting key.

    Names the file and the key only -- never the value of any key.  Called once
    at supervisor start with the supervisor as owner.
    """
    try:
        conflicts = env_conflicts(argv)
    except Exception as error:
        owner._debug(f"native-compaction-env-scan-failed error={type(error).__name__}")
        return
    for item in conflicts:
        owner._guard_log(
            "native-compaction-env-conflict",
            file=str(item.get("file", ""))[:200],
            key=str(item.get("key", "")),
        )


def _input_veto(owner, condition: str) -> None:
    """Log which quiet-check condition fired.

    Round 5 (item 3 watch): a spurious veto -- a Claude TUI that repaints while
    idle makes the PTY readable through select(0) -- must be told apart from a
    real one, so the guard event names the condition.
    """
    logger = getattr(owner, "_guard_log", None)
    if callable(logger):
        try:
            logger("owner-input-not-quiet", condition=condition)
        except Exception:
            pass


def seat_idle_for_compaction(owner) -> bool:
    """Round 7 (Telegram 11235): idle for compaction is the Stop boundary plus
    the safety checks -- NOT background work.

    A seat whose ``active`` status comes only from non-turn activity (a
    background Bash shell's, Monitor task's or background agent's
    Notification hook) counts as idle; a genuinely open turn
    (``turn_open``) does not.  Unknown owners fail closed: an ``active``
    status without the activity-only marker is treated as a live turn.
    """
    status = getattr(owner, "status", None)
    if status == "idle":
        return True
    if status != "active":
        return False
    return bool(getattr(owner, "activity_only_active", False)) and not bool(
        getattr(owner, "turn_open", False)
    )


def owner_input_quiet(owner):
    """Check pending input and PTY ownership before synchronous paging work.

    A veto logs ``owner-input-not-quiet`` with the condition that fired:
    ``transcript-uncertain-or-partial``, ``status-not-idle``, ``queued-input``
    (MailCortex input pending), ``no-classifier``, ``pty-not-owned``,
    ``pty-readable`` (select(0) saw PTY output) or ``error:<TypeName>``.

    "idle is idle" (2026-12-11): idle is decided from transcript and
    lifecycle state ONLY -- never from the screen classification.  A draft in
    the input box, a Tip line, an update banner or an unrecognised screen is
    NOT a veto (there is no ``draft`` condition any more): the supervisor
    captures a readable draft before the relaunch and types it back
    unsubmitted, and compacts anyway when it cannot be read.

    Round 7: ``status-not-idle`` fires only when the seat is not idle for
    compaction (see seat_idle_for_compaction); background work alone does
    not veto.
    """
    try:
        drain = getattr(owner, "_drain_compaction_events", None)
        if callable(drain):
            drain()
        gate = getattr(owner, "transcript_gate_active", None)
        uncertain = gate() if callable(gate) else getattr(owner, "transcript_gate_blocked", False)
        if uncertain or getattr(owner, "transcript_partial", b""):
            _input_veto(owner, "transcript-uncertain-or-partial")
            return False
        classifier = getattr(owner, "screen_classifier", None)
        if not seat_idle_for_compaction(owner):
            _input_veto(owner, "status-not-idle")
            return False
        if getattr(owner, "mailcortex_input_dirty", False):
            # A failed wake latch must not outlive a later completed main
            # turn with an owned prompt. The unknown delivery receipt
            # remains unknown: this never resends or consumes that message.
            # "idle is idle": the prompt-box read is no longer part of this
            # reconciliation -- a draft does not keep the latch closed.
            delivery = getattr(owner, "mailcortex_delivery", None) or {}
            settled = (delivery.get("status") == "unknown"
                       and _mailcortex_latch_settled_after_turn(owner, delivery))
            if settled:
                owner.mailcortex_input_dirty = False
                owner._guard_log("input-latch-reconciled", reason="later-completed-empty-main-turn")
            else:
                _input_veto(owner, "queued-input")
                return False
        if classifier is None:
            _input_veto(owner, "no-classifier")
            return False
        if not owner._pty_still_owned():
            _input_veto(owner, "pty-not-owned")
            return False
        selector = getattr(owner, "selector", None)
        if selector is not None and selector.select(0):
            _input_veto(owner, "pty-readable")
            return False
        return True
    except (OSError, ValueError) as error:
        _input_veto(owner, f"error:{type(error).__name__}")
        return False


def source_digest_matches(source, digest):
    import hashlib
    try:
        return hashlib.sha256(source.read_bytes()).digest() == digest
    except OSError:
        return False


def selector_quiet_for_adoption(selector) -> bool:
    """True when nothing but the transcript-folder watcher is pending.

    Bunta, 2026-12-04: the compactor saves its compacted copy INTO the watched
    transcript folder, so the seat's own inotify watcher became readable and
    every pass vetoed itself ("source-or-input-changed-before-stop") with the
    live transcript unchanged.  Inotify is not evidence of change here: the
    sha256 digest check and appended-tail adoption cover real writes.  Server,
    stdin and PTY master events still veto.
    """
    if selector is None:
        return True
    return not any(key.data != "inotify" for key, _ in selector.select(0))


def source_still_current_reason(owner, source, digest, epoch):
    """Which condition of the compare-and-swap gate failed, by name.

    The boolean gate answered one word -- False -- for nine different facts, and
    Bunta's Honey seats then logged ``source-or-input-changed-before-stop`` for
    every one of them.  The conditions themselves are unchanged: naming a
    failure must never loosen a veto.

    Returns "current" when every condition still holds, else one of:
    ``session-changed``, ``pid-changed``, ``timer-generation-changed``,
    ``idle-anchor-changed``, ``status-not-idle``, ``queued-input``,
    ``source-changed``, ``no-classifier``, ``pty-not-owned``,
    ``pty-readable``, ``epoch-unavailable`` or ``error:<TypeName>``.

    "idle is idle" (2026-12-11): there is no ``draft`` condition any more --
    the screen classification never vetoes adoption; a readable draft is
    captured and restored around the relaunch instead.
    """
    import hashlib
    try:
        drain = getattr(owner, "_drain_compaction_events", None)
        if callable(drain):
            drain()
        gate = getattr(owner, "transcript_gate_active", None)
        uncertain = gate() if callable(gate) else getattr(owner, "transcript_gate_blocked", False)
        if uncertain:
            return "transcript-uncertain"
        if getattr(owner, "transcript_partial", b""):
            return "transcript-partial"
        if not isinstance(epoch, tuple) or len(epoch) != 4:
            return "epoch-unavailable"
        try:
            current_epoch = (owner.session_id, owner.pid, owner.timer_generation,
                             owner._idle_anchor())
        except (AttributeError, TypeError):
            return "epoch-unavailable"
        if epoch != current_epoch:
            for index, name in enumerate(("session-changed", "pid-changed",
                                          "timer-generation-changed",
                                          "idle-anchor-changed")):
                if epoch[index] != current_epoch[index]:
                    return name
            return "epoch-changed"
        # Round 7: only a genuinely open turn (not background activity) vetoes
        # adoption here.
        if not seat_idle_for_compaction(owner):
            return "status-not-idle"
        if getattr(owner, "mailcortex_input_dirty", False):
            return "queued-input"
        if hashlib.sha256(source.read_bytes()).digest() != digest:
            return "source-changed"
        classifier = getattr(owner, "screen_classifier", None)
        if classifier is None:
            return "no-classifier"
        if not owner._pty_still_owned():
            return "pty-not-owned"
        if not selector_quiet_for_adoption(getattr(owner, "selector", None)):
            return "pty-readable"
        return "current"
    except (OSError, ValueError) as error:
        return f"error:{type(error).__name__}"


def source_still_current(owner, source, digest, epoch):
    """Compare-and-swap gate after a local pass; pending inputs veto adoption."""
    return source_still_current_reason(owner, source, digest, epoch) == "current"


def source_adoption_permitted(owner, epoch):
    """Every source_still_current condition EXCEPT the byte digest itself.

    R-0070 (round 15): a pass is re-applied over appended records, never
    abandoned, but only while the seat is otherwise unchanged -- same session,
    pid and timer generation, idle for compaction, no queued input and a quiet
    PTY.  A seat in a live turn still abandons.  "idle is idle" (2026-12-11):
    no draft condition -- the screen reader never vetoes adoption.
    """
    try:
        drain = getattr(owner, "_drain_compaction_events", None)
        if callable(drain):
            drain()
        gate = getattr(owner, "transcript_gate_active", None)
        uncertain = gate() if callable(gate) else getattr(owner, "transcript_gate_blocked", False)
        if uncertain or getattr(owner, "transcript_partial", b""):
            return False
        if epoch != (owner.session_id, owner.pid, owner.timer_generation, owner._idle_anchor()):
            return False
        if not seat_idle_for_compaction(owner) or getattr(owner, "mailcortex_input_dirty", False):
            return False
        classifier = getattr(owner, "screen_classifier", None)
        if classifier is None:
            return False
        if not owner._pty_still_owned():
            return False
        return selector_quiet_for_adoption(getattr(owner, "selector", None))
    except (OSError, ValueError):
        return False


def adopt_appended_tail(owner, module, source, copy_path, target, digest, epoch):
    """Finish a pass whose only source change is APPENDED records (R-0070).

    Bunta's seats installed, verified and swapped three passes in one day and
    threw every one away at ``source-or-input-changed-before-stop`` because new
    mail landed mid-pass.  When the copy is still a byte-exact prefix of the
    source the cut is simply re-applied: the engine appends the new tail to
    ``target`` (the compacted copy before install, the installed session after),
    links it to the compacted chain and re-runs the identity and chain checks.

    ``epoch`` None means "no owner gate" -- used after the child has already
    been stopped for the relaunch, where no input can be admitted any more.
    Returns (ok, new_digest, detail); a changed prefix still abandons.
    """
    detail = {"appended": 0, "reason": None}
    import hashlib
    try:
        current = hashlib.sha256(pathlib.Path(source).read_bytes()).digest()
    except OSError:
        detail["reason"] = "source-unreadable"
        return False, digest, detail
    if current == digest:
        # The gate said "changed" but the bytes have not: there is nothing to
        # adopt, and the caller keeps its original refusal.
        detail["reason"] = "digest-unchanged"
        return False, digest, detail
    if epoch is not None and not source_adoption_permitted(owner, epoch):
        detail["reason"] = "gate-veto"
        return False, digest, detail
    try:
        check = module.extend_compacted_with_appended_tail(target, copy_path, source)
    except Exception as error:  # a broken adoption must never take the seat down
        detail["reason"] = "extend-error:{}".format(type(error).__name__)
        return False, digest, detail
    detail["appended"] = int(check.get("appended") or 0)
    detail["reason"] = check.get("reason")
    detail["appended_uuids"] = list(check.get("appended_uuids") or [])
    if not check.get("ok"):
        return False, digest, detail
    return True, current, detail


def human_relocation_accepted(report) -> bool:
    """Operator ruling (Telegram 10666, 2026-11-28): a changed human word is
    accepted ONLY when it was relocated into the index, never edited.

    Round 5 (item 2): this is a PROOF, not a count.  The compactor reports
    ``human_words_changed_keys`` -- the stable keys (record uuid plus block
    index) of every changed human block -- and ``human_blocks_relocated_keys``,
    the keys of the relocated blocks.  True iff the two SETS are equal (every
    changed block is exactly a relocated one: an in-place edit of one block
    combined with a relocation of another, even with equal counts, refuses),
    ``human_relocation_missing`` is empty (every relocated block is present in
    the index) and ``human_relocation_mismatch`` is empty (every relocated
    block's index body is byte-identical to the original text).  A report
    without the key sets, or that is not a dict, fails closed.
    """
    if not isinstance(report, dict):
        return False
    changed = report.get("human_words_changed_keys")
    relocated = report.get("human_blocks_relocated_keys")
    if not isinstance(changed, list) or not isinstance(relocated, list):
        return False
    if set(changed) != set(relocated):
        return False
    return not report.get("human_relocation_missing") and not report.get(
        "human_relocation_mismatch"
    )


def _child_alive(pid) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def schedule_offline_retry(owner, delays) -> bool:
    """D4a + round 9 (R-0069): arm the next bounded retry of a FAILED pass.

    Re-arm once after delays[0] (60 s), then once after delays[1] (600 s), then
    stop: the count is never above len(delays) until a new Stop resets
    owner.offline_compact_retry_count.  The armed one-shot compact timer fires
    through the supervisor's attempt(purpose="compact"), i.e. the deterministic
    pass only.  Every failure has already logged offline-compact:failed before
    this runs.  Returns True when a retry was armed.

    Round 9 (R-0069, Telegram 11257): the armed retry is NOT a fixed clock.  It
    may fire only after CONTINUOUS idle since it was armed -- the arming context
    (wall time, completed-turn epoch) is recorded here and the fire path asks
    offline_retry_continuous_idle() before running anything.  Any activity
    cancels the armed timer (cancel() clears owner.offline_retry_timer); the
    next Stop re-arms the normal idle timer and resets the budget.
    """
    owner.offline_retry_timer = False
    count = int(getattr(owner, "offline_compact_retry_count", 0))
    if count >= len(delays):
        return False
    pid = getattr(owner, "pid", None)
    if not (
        getattr(owner, "enabled", False)
        and (getattr(owner, "dirty", False)
             or getattr(owner, "context_full_pending", False))
        and getattr(owner, "status", "") in {"idle", "active"}
        and not getattr(owner, "compacting", False)
        and pid
        and _child_alive(pid)
        and getattr(owner, "timer_deadline", None) is None
        and not getattr(owner, "recovery_pending", False)
    ):
        return False
    delay = float(delays[count])
    owner.offline_compact_retry_count = count + 1
    # Round 9 (R-0069): the fire path re-checks continuous idle against this
    # arming context; a retry never runs on the delay alone.
    owner.offline_retry_armed_at = time.time()
    owner.offline_retry_armed_epoch = (
        getattr(owner, "session_id", None),
        getattr(owner, "completed_turn_epoch", None),
    )
    owner.offline_retry_timer = True
    reason = f"offline-compact-retry:{count + 1}"
    owner.timer_generation = int(getattr(owner, "timer_generation", 0)) + 1
    owner.timer_deadline = time.time() + delay
    owner.timer_kind = "compact"
    owner.rearm_count = int(getattr(owner, "rearm_count", 0)) + 1
    owner.last_rearm_reason = reason
    owner.last_state_transition = f"rearmed:{reason}"
    owner._debug(f"rearmed channel={reason} delay={int(delay)}")
    owner._guard_log(
        "rearmed",
        kind="compact",
        reason=reason,
        delay=int(delay),
        retry=count + 1,
        max_retries=len(delays),
        rearm_count=owner.rearm_count,
    )
    owner._write_state()
    return True


def _retry_activity_anchor(owner) -> float | None:
    """The most recent activity of any kind that moves the idle window.

    Same four anchors the supervisor's own _idle_anchor() uses, recomputed here
    so a plain owner (a test fixture) needs no supervisor method.
    """
    values = []
    for name in (
        "last_normal_stop",
        "last_local_input",
        "last_lifecycle_activity",
        "transcript_activity_at",
    ):
        value = getattr(owner, name, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            values.append(float(value))
    return max(values) if values else None


def offline_retry_continuous_idle(owner) -> tuple[bool, str]:
    """Round 9 (R-0069, Telegram 11257): may the armed failure retry fire NOW?

    A failure retry runs only after continuous idle since it was armed:

    * the completed-turn epoch is unchanged (no new Stop, no prompt-submit
      since arming) -- "epoch-changed";
    * no turn is open, and no session/lifecycle, transcript or terminal input
      activity happened after the arming instant -- "turn-open" /
      "activity-<anchor>";
    * the FULL idle window has elapsed at fire time, the same window a fresh
      idle trigger waits for -- "idle-window-open" (or "window-unmeasured"
      when the window cannot be proven, failing closed).

    Returns (True, "continuous-idle") only when all three hold.
    """
    armed_at = getattr(owner, "offline_retry_armed_at", None)
    armed_epoch = getattr(owner, "offline_retry_armed_epoch", None)
    if not isinstance(armed_at, (int, float)) or isinstance(armed_at, bool) or armed_epoch is None:
        return False, "not-armed"
    if armed_epoch != (
        getattr(owner, "session_id", None),
        getattr(owner, "completed_turn_epoch", None),
    ):
        return False, "epoch-changed"
    if getattr(owner, "turn_open", False):
        return False, "turn-open"
    for name in (
        "last_lifecycle_activity",
        "last_local_input",
        "transcript_activity_at",
        "last_normal_stop",
    ):
        value = getattr(owner, name, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > armed_at:
            return False, "activity-" + name
    window = getattr(owner, "cache_idle_seconds", None)
    if not isinstance(window, (int, float)) or isinstance(window, bool) or window <= 0:
        return False, "window-unmeasured"
    anchor = _retry_activity_anchor(owner)
    if anchor is None or time.time() - anchor < float(window):
        # R-0299/R-0419: a size-triggered or full-context retry already waited
        # its own failure delay; the 55-minute idle window is not its gate.
        if size_due(owner) or getattr(owner, "context_full_pending", False):
            return True, "continuous-idle"
        return False, "idle-window-open"
    return True, "continuous-idle"


REFUSAL_RECHECK_SECONDS_ENV = "CLAUDE_IDLE_COMPACT_REFUSAL_RECHECK_SECONDS"


def refusal_recheck_seconds() -> float:
    """Round 7: how often a refused fired trigger re-checks (default 60 s)."""
    raw = os.environ.get(REFUSAL_RECHECK_SECONDS_ENV, "").strip()
    try:
        value = float(raw) if raw else 60.0
    except ValueError:
        value = 60.0
    return max(0.05, value)


def schedule_offline_refusal_recheck(owner) -> bool:
    """Round 7 (Telegram 11235): arm the next re-check of a REFUSED fired pass.

    A refusal is never terminal.  When an idle or size timer fires and the
    pass is refused (session-active, already-compacting, no-normal-stop,
    pending input, ...), the same one-shot compact timer is re-armed after
    refusal_recheck_seconds() until the pass runs or a genuinely new turn
    starts (prompt-submit cancels the timer and resets the budget; a new
    Stop resets it too).  The loop is BOUNDED to the cache window plus one
    size check: at most ceil(cache_idle_seconds / delay) + 1 re-checks, so a
    wedged seat cannot loop forever -- OFFLINE_STALL_SECONDS past the fired
    timer raises one OPERATOR_ALERT instead.  Returns True when armed.
    """
    delay = refusal_recheck_seconds()
    cache_window = float(getattr(owner, "cache_idle_seconds", 0) or 0)
    if cache_window > 0:
        max_rechecks = int(cache_window // delay) + 2  # cache window + one size check
    else:
        max_rechecks = 2
    count = int(getattr(owner, "offline_refusal_recheck_count", 0))
    if count >= max_rechecks:
        return False
    pid = getattr(owner, "pid", None)
    if not (
        getattr(owner, "enabled", False)
        and getattr(owner, "dirty", False)
        and getattr(owner, "status", "") in {"idle", "active"}
        and not getattr(owner, "compacting", False)
        and pid
        and _child_alive(pid)
        and getattr(owner, "timer_deadline", None) is None
        and not getattr(owner, "recovery_pending", False)
    ):
        return False
    owner.offline_refusal_recheck_count = count + 1
    reason = f"offline-compact-recheck:{count + 1}"
    owner.timer_generation = int(getattr(owner, "timer_generation", 0)) + 1
    owner.timer_deadline = time.time() + delay
    owner.timer_kind = "compact"
    owner.rearm_count = int(getattr(owner, "rearm_count", 0)) + 1
    owner.last_rearm_reason = reason
    owner.last_state_transition = f"rearmed:{reason}"
    owner._debug(f"rearmed channel={reason} delay={delay}")
    owner._guard_log(
        "rearmed",
        kind="compact",
        reason=reason,
        delay=round(delay, 3),
        recheck=count + 1,
        max_rechecks=max_rechecks,
        refusal=getattr(owner, "last_gate_rejection_reason", None),
        rearm_count=owner.rearm_count,
    )
    owner._write_state()
    return True

def _resume_id(argv):
    for index, token in enumerate(argv):
        if token in {"--resume", "-r"} and index + 1 < len(argv):
            return argv[index + 1]
        if token.startswith("--resume="):
            return token.split("=", 1)[1]
    return None


def startup_compact(owner, module, *, strategy, idle_seconds=3300) -> str:
    """Before the first launch, fold a resumed session too large to wake cold.

    A fresh supervisor has seen no turn and knows no size, so nothing else would
    compact until a message had already paid for the whole cold context
    (Telegram 12584, 06 Dec 2026). No model call. A failed or unmeasured
    preparation is a launch refusal, never permission to ingest cold history.
    """
    import datetime, hashlib, shutil, uuid

    sid = _resume_id(owner.argv)
    if not sid:
        return "not-applicable"
    if not re.fullmatch(r"[A-Za-z0-9-]{8,64}", sid) or module is None:
        return "preparation-unavailable"
    if not owner.enabled:
        return "not-applicable"
    found = [p for p in owner.compact_projects_dir.glob(f"*/{sid}.jsonl") if p.is_file() and not p.is_symlink()]
    if len(found) != 1:
        return "no-transcript"
    source = found[0]
    records = module.load_records(source)
    chain = module.parent_chain(records)
    loaded = set(chain)
    # Measure what a resume loads.  A folded file still carries the old, large
    # usage figures, so those cannot say how big it is now.
    chars = sum(len(json.dumps((r.get("message") or {}).get("content", ""), ensure_ascii=False))
                for r in records if r.get("uuid") in loaded)
    if chars / owner.offline_compact_chars_per_token <= owner.offline_compact_ceiling:
        return "small"
    load_boundary = getattr(owner, "_load_main_idle_checkpoint", None)
    boundary = load_boundary(source, sid) if callable(load_boundary) else None
    if boundary is None:
        owner._guard_offline("failed", at="startup", reason="main-idle-continuity-unverified")
        return "failed"
    owner.startup_idle_boundary = boundary
    if time.time() < boundary["anchor"] + idle_seconds:
        return "warm"

    def failed(reason):
        owner._guard_offline("failed", at="startup", reason=reason)
        return "failed"

    # Only the engine the seat chose.  This path folds with "index"; a seat set
    # to "fold" or "page" is left alone, and a misspelt setting refuses aloud
    # like every other offline pass.
    if strategy is None:
        return failed("unknown-strategy")
    if strategy != "index":
        return failed("startup-strategy-unavailable")

    workdir = owner._compaction_workdir()
    owner._guard_offline("start", at="startup", source=source.name, workdir=str(workdir))
    copy, out = workdir / "source.jsonl", workdir / "compacted.jsonl"
    shutil.copyfile(source, copy)
    os.chmod(copy, 0o600)
    result = module.index_fold(
        copy, out, workdir / "archive",
        ceiling_tokens=owner.offline_compact_ceiling,
        chars_per_token=owner.offline_compact_chars_per_token,
        harness=owner.harness_baseline(), pointer_source=str(source),
        fixed_overhead_tokens=owner.fixed_overhead_tokens(),
        pinned_uuids=module.load_pins(sid), facts=module.load_facts(sid),
    )
    report = result.report or {}
    if not result.ok:
        if result.reason == "no-elision-needed":
            owner.offline_compact_stage = None
            return "small"
        return failed(str(result.reason))
    if not human_relocation_accepted(report):
        return failed("human-words-changed")
    if report.get("identity_preserved") is not True:
        return failed("identity-not-preserved")
    if not report.get("ceiling_met"):
        if report.get("ceiling_reason") not in {"tail-exceeds-ceiling", "overhead-exceeds-ceiling"}:
            return failed("ceiling-not-met")
        owner._guard_log("offline-compact:over-ceiling", at="startup", reason=report.get("ceiling_reason"),
                         total_reload_tokens=report.get("total_reload_tokens"),
                         ceiling_tokens=owner.offline_compact_ceiling)
    if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(copy.read_bytes()).digest():
        return failed("source-or-input-changed")
    new = str(uuid.uuid4())
    installed = module.install_as_session(out, source.parent, new)
    try:
        after = module.load_records(installed)
        kept = module.parent_chain(after)
        ids = {r.get("uuid") for r in after if r.get("uuid")}
        note = report.get("page_note_uuid")
        if not (kept and note and kept[-1] == note and chain and chain[0] in kept
                and set(kept[:-1]) <= set(chain)
                and all(r.get("parentUuid") in (None, "") or r.get("parentUuid") in ids for r in after)):
            return failed("chain-mismatch")
        owner.session_override = new
    finally:
        # A session nobody will resume is never left beside the real one.
        if owner.session_override != new:
            installed.unlink(missing_ok=True)
    owner.startup_idle_boundary = None
    owner.main_idle_checkpoint = None
    owner._guard_offline("swap", at="startup", from_session=sid[:8], to_session=new)
    owner.offline_compact_stage = None
    return "compacted"
