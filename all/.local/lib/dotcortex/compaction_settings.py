"""Child --settings merge and native-compaction env scan for claude-warm.

D3a: a launcher that already passes --settings must not silently keep native
idle compaction on, so the required keys are MERGED into whatever --settings
the argv carries.  D3c: a settings file's env block is applied by Claude after
launch, so any of the native-compaction env keys set to something other than
"1" in a settings file is a conflict and is reported by file and key only.
"""
from __future__ import annotations

import json
import os
import pathlib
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


class SettingsUnreadable(Exception):
    """A --settings source that cannot be read or parsed; the launch refuses."""

    def __init__(self, path: str, detail: str):
        super().__init__(f"{path}: {detail}")
        self.path = path
        self.detail = detail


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


def merge_settings_argv(argv: list[str], *, state_dir, channel: str) -> list[str]:
    """Force the required compaction keys into the argv's --settings.

    No --settings: append ``--settings <json of the three keys>``.  Inline JSON
    (value starts with "{"): parse, set the three keys (overriding), re-serialise
    in place.  A file path: read and parse it -- it may be root-owned and
    read-only, so it is NEVER written -- set the three keys, write the merged
    JSON to a 0600 file under the supervisor's state dir named per channel, and
    substitute that path.  An unreadable source raises SettingsUnreadable and
    the caller refuses to launch.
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
        data["env"] = {**(data.get("env") or {}), **required["env"]}
        replacement = json.dumps(data, sort_keys=True)
    else:
        source = pathlib.Path(value).expanduser()
        data = _read_json_file(source)
        data.update(REQUIRED_CHILD_SETTINGS)
        data["env"] = {**(data.get("env") or {}), **required["env"]}
        state_dir = pathlib.Path(state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        merged = state_dir / f"{channel}.child-settings.json"
        payload = json.dumps(data, sort_keys=True, indent=1) + "\n"
        fd = os.open(str(merged), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.chmod(merged, 0o600)
        replacement = str(merged)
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


def settings_sources(argv: list[str], *, home=None, cwd=None) -> list[tuple[str, object]]:
    """The (label, parsed-or-None) settings sources Claude would apply.

    ~/.claude/settings.json, ~/.claude/settings.local.json,
    <cwd>/.claude/settings.json, <cwd>/.claude/settings.local.json, and the
    argv's own --settings source (inline JSON or file).  HOME/cwd can be
    overridden for tests via CLAUDE_WARM_HOME_OVERRIDE / CLAUDE_WARM_CWD_OVERRIDE.
    Unreadable sources are returned as None and skipped by the scan.
    """
    home = pathlib.Path(home) if home is not None else _override_home()
    cwd = pathlib.Path(cwd) if cwd is not None else _override_cwd()
    sources: list[tuple[str, object]] = []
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


def env_conflicts(argv: list[str], *, home=None, cwd=None) -> list[dict]:
    """Settings env blocks that re-enable a native compaction knob (D3c).

    Returns [{"file": ..., "key": ...}] for every source whose env block sets
    one of ENV_CONFLICT_KEYS to anything other than "1".  Values are never
    returned or logged -- only the file and the key.
    """
    conflicts: list[dict] = []
    for label, data in settings_sources(argv, home=home, cwd=cwd):
        if not isinstance(data, dict):
            continue
        env = data.get("env")
        if not isinstance(env, dict):
            continue
        for key in ENV_CONFLICT_KEYS:
            if key in env and str(env[key]) != "1":
                conflicts.append({"file": label, "key": key})
    return conflicts


def size_trigger_tokens() -> int:
    """CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS, read per call.  NO default.

    Unset, empty, non-numeric or 0 means OFF; the operator chooses the number
    and it is set nowhere in this code (D4b).
    """
    raw = os.environ.get("CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS", "").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        return 0


def offline_compact_due(
    *,
    status: str,
    idle_age: float | None,
    cache_idle_seconds: float | None,
    usage_limited: bool,
    current_tokens: int | None = None,
) -> tuple[bool, str]:
    """Is the deterministic pass due?  The cold boundary, plus the size trigger.

    A large session is the NORMAL state and is paid for out of the provider
    prompt cache, so size alone must never trigger a pass -- except the
    operator-armed CLAUDE_IDLE_COMPACT_SIZE_TRIGGER_TOKENS (D4b: no default,
    unset/0 = off): with native auto-compaction off, a busy seat on a warm
    cache never reaches a cold boundary and would grow into the hard limit.
    Due when (a) idle and the cache is at/past its compact-before boundary,
    (b) usage-limited, or (c) the size trigger is set and current_tokens
    reaches it -- even on a warm cache, reason "size-trigger".  A warm cache
    on an active seat is CORRECT inaction, ``not-due``, never a failure.
    """
    if status == "active":
        return False, "seat-active"
    if usage_limited:
        return True, "usage-limited"
    if idle_age is None or cache_idle_seconds is None:
        return True, "cache-unmeasured"
    if idle_age < cache_idle_seconds:
        trigger = size_trigger_tokens()
        if trigger > 0 and current_tokens is not None and current_tokens >= trigger:
            return True, "size-trigger"
        return False, "cache-warm"
    return True, "cache-cold"


def apply_child_settings(owner, argv: list[str]) -> list[str]:
    """D3a: merge the required keys into the argv's --settings, logging on owner.

    Raises SettingsUnreadable -- after logging ``idle-compaction-settings-
    unreadable`` on the owner, which is in claude-warm's OPERATOR_ALERT_EVENTS
    -- when a --settings source cannot be read or parsed; the caller then
    refuses to launch.
    """
    try:
        return merge_settings_argv(argv, state_dir=owner.state_root, channel=owner.channel)
    except SettingsUnreadable as error:
        owner._guard_log(
            "idle-compaction-settings-unreadable",
            file=str(error.path)[:200],
            detail=str(error.detail)[:120],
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


def source_digest_matches(source, digest):
    import hashlib
    try:
        return hashlib.sha256(source.read_bytes()).digest() == digest
    except OSError:
        return False


def source_still_current(owner, source, digest, epoch):
    """Compare-and-swap gate after a local pass; pending inputs veto adoption."""
    import hashlib
    try:
        if epoch != (owner.session_id, owner.pid, owner.timer_generation, owner._idle_anchor()):
            return False
        if (owner.status == "active" or getattr(owner, "mailcortex_input_dirty", False)
                or hashlib.sha256(source.read_bytes()).digest() != digest):
            return False
        classifier = getattr(owner, "screen_classifier", None)
        if classifier is None or classifier.prompt_input_state() != "empty":
            return False
        if not owner._pty_still_owned():
            return False
        selector = getattr(owner, "selector", None)
        return selector is None or not selector.select(0)
    except (OSError, ValueError):
        return False


def human_relocation_accepted(report) -> bool:
    """Operator ruling (Telegram 10666, 2026-11-28): a changed human word is
    accepted ONLY when it was relocated into the index, never edited.

    True iff ALL of: ``human_words_changed == human_blocks_relocated`` (every
    changed word is a relocation, not an edit), ``human_relocation_missing`` is
    empty (every relocated block is present in the index) and
    ``human_relocation_mismatch`` is empty (every relocated block's index body
    is byte-identical to the original text).  A report without the keys counts
    as "nothing changed"; anything that is not a dict is never accepted, so a
    missing or garbled report fails closed.
    """
    if not isinstance(report, dict):
        return False
    changed = report.get("human_words_changed") or 0
    relocated = report.get("human_blocks_relocated") or 0
    if changed != relocated:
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
    """D4a: arm the next bounded retry of a FAILED deterministic pass.

    Re-arm once after delays[0] (60 s), then once after delays[1] (600 s), then
    stop: the count is never above len(delays) until a new Stop resets
    owner.offline_compact_retry_count.  The armed one-shot compact timer fires
    through the supervisor's attempt(purpose="compact"), i.e. the deterministic
    pass only.  Every failure has already logged offline-compact:failed before
    this runs.  Returns True when a retry was armed.
    """
    count = int(getattr(owner, "offline_compact_retry_count", 0))
    if count >= len(delays):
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
    delay = float(delays[count])
    owner.offline_compact_retry_count = count + 1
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
