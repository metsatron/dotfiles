"""Idle compaction: compact a main session before its provider's prompt cache expires.

A resumed session whose prompt cache has expired is re-read in full at the
uncached price on the next turn.  Compacting shortly before the cache expires
runs the compaction turn at the cached price and leaves a small context for
the next turn.  The provider decides when the cache expires, so each provider
has its own idle threshold:

- Claude: the fleet's OFFLINE compactor (DotCortex ``offline_compact.index_fold``),
  never ``/compact``.  A copy of the transcript is folded locally (no model
  call), installed under a new session id and the chat is pointed at it; the
  original stays.  Due at 55 minutes idle, at 85 of 100 of the context window,
  or when the session has hit "Prompt is too long".
- Codex: ``thread/compact/start`` through a short-lived ``codex app-server``.
  Conservative default 25/30 minute evaluation window for Codex routes.
  Verified ChatGPT subscriptions suppress this idle-cache action; the reviewed
  provider assurance does not establish physical cache residency.

A session is compacted at most once per idle period: the ``last_active``
value it was compacted at is persisted, so a restart never repeats it.  A
session that is already past its cache window is skipped (compacting it would
pay the uncached price that idle compaction exists to avoid).  The per-session
lock is held for the whole compaction, so a user message waits for it instead
of racing a second writer onto the same transcript.

Settings come from the optional ``idle_compaction`` object in config.json
(AgentConfig ignores unknown keys, so no schema change is needed).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import importlib.util
import logging
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ductor_bot.cli.types import AgentRequest

if TYPE_CHECKING:
    from ductor_bot.orchestrator.core import Orchestrator
    from ductor_bot.session.manager import SessionData

logger = logging.getLogger(__name__)

_STATE_FILE = "idle_compaction.json"

# -- offline compaction (Claude) ------------------------------------------------
_COMPACTED_FILE = "offline_compaction.json"
_WORK_DIR = "offline-compact"
_CONVERSATION_CEILING = 70_000  # R-0070: conversation kept above the fixed harness
_SIZE_PERCENT = 85  # R-0449
_KEEP_RUNS = 5
_FALLBACK_FIXED = 45_000  # the library's own floor when nothing was measured


def _library_root() -> Path:
    """The override, else a stowed checkout, else the system checkout."""
    override = os.environ.get("DUCTOR_OFFLINE_COMPACT_LIB")
    if override:
        return Path(override)
    stowed = Path.home() / ".local/lib/dotcortex"
    if (stowed / "offline_compact.py").is_file():
        return stowed
    return Path("/usr/local/share/dotcortex/DotCortex/all/.local/lib/dotcortex")


def _library(name: str) -> Any:
    """Load a module from the installed fleet library (never a private copy)."""
    key = f"dotcortex_{name}"
    if key in sys.modules:
        return sys.modules[key]
    root = _library_root()
    spec = importlib.util.spec_from_file_location(key, root / f"{name}.py")
    if spec is None or spec.loader is None:
        msg = f"offline compaction library missing: {name}"
        raise RuntimeError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def _project_dir(workspace: Path) -> Path:
    return Path.home() / ".claude/projects" / re.sub(r"[^A-Za-z0-9]", "-", str(workspace))


def _context_of(line: bytes) -> tuple[int, bool] | None:
    """(input tokens, hit the limit) for a main-chain assistant record."""
    if b'"assistant"' not in line:
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if record.get("type") != "assistant" or record.get("isSidechain"):
        return None
    message = record.get("message") or {}
    if message.get("model") == "<synthetic>":
        content = message.get("content")
        text = " ".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        ) if isinstance(content, list) else str(content or "")
        return (0, True) if text.strip().startswith("Prompt is too long") else None
    usage = message.get("usage") or {}
    total = sum(int(usage.get(k) or 0) for k in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return (total, False) if total else None


def _first_context(path: Path, start: int = 0) -> int | None:
    with path.open("rb") as handle:
        handle.seek(start)
        for line in handle:
            found = _context_of(line)
            if found and not found[1]:
                return found[0]
    return None


def _last_context(path: Path, start: int = 0) -> tuple[int, bool]:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(start, handle.tell() - 8 * 1024 * 1024))
        lines = handle.read().split(b"\n")
    for line in reversed(lines):
        found = _context_of(line)
        if found:
            return found
    return (0, False)


def _load_compacted(home: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((home / _COMPACTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _fixed_overhead(home: Path, source: Path, sid: str) -> int:
    """Tokens every reload carries regardless (system prompt, memory, CLAUDE.md)."""
    record = _load_compacted(home).get(sid, {})
    known = record.get("fixed")
    if not (isinstance(known, int) and known > 0):
        return _first_context(source) or _FALLBACK_FIXED
    # The fixed load moves when the memory or instruction files change: the
    # first turn after the fold shows what it is now, less what the fold kept.
    first = _first_context(source, int(record.get("bytes") or 0))
    kept = int(record.get("kept") or 0)
    return first - kept if first and first > kept else known


def _measure(home: Path, source: Path, sid: str, model: str) -> tuple[int, str | None]:
    """(conversation tokens above the fixed harness, urgent reason or None).

    Uses the provider's own token counts.  The library's estimate counts the
    stored system-prompt snapshot as conversation, so it cannot gate a fold.
    """
    if not source.is_file():
        return 0, None
    # A folded session still holds its history, old errors included: only what
    # was appended after installation says anything about its size now.
    installed = _load_compacted(home).get(sid, {}).get("bytes")
    tokens, too_long = _last_context(source, int(installed or 0))
    if too_long:
        return _CONVERSATION_CEILING, "prompt-too-long"
    if not tokens:
        return 0, None
    conversation = tokens - _fixed_overhead(home, source, sid)
    window = 1_000_000 if "[1m]" in model or tokens > 200_000 else 200_000
    full = tokens >= window * _SIZE_PERCENT // 100
    return conversation, "context-size" if full and conversation >= _CONVERSATION_CEILING else None


def _drop_snapshots(path: Path) -> int:
    """Remove stored system-prompt snapshots from the folded copy.

    On resume the CLI reuses a stored snapshot and ignores what it is passed, so
    a folded session would keep the old memory text, one copy per resume.  Each
    removed record's children are re-parented to its parent.
    """
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    gone = {
        r["uuid"]: r.get("parentUuid")
        for r in records
        if r.get("uuid") and (r.get("attachment") or {}).get("type") == "prompt_snapshot"
    }
    if not gone:
        return 0
    kept = []
    for record in records:
        if record.get("uuid") in gone:
            continue
        for key in ("parentUuid", "logicalParentUuid", "leafUuid"):
            while record.get(key) in gone:
                record[key] = gone[record[key]]
        kept.append(record)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), encoding="utf-8")
    return len(gone)


def _offline_fold(home: Path, source: Path, sid: str) -> tuple[str | None, str]:
    """Fold a COPY of *source* and install it as a new session.

    Returns (new session id, "done") or (None, "not-needed" / "failed").
    The original transcript is never written.
    """
    oc = _library("offline_compact")
    settings = _library("compaction_settings")
    root = home / _WORK_DIR
    run = root / f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}"
    run.mkdir(parents=True)
    for directory in (root, run):
        os.chmod(directory, 0o700)
    copy = run / "source.jsonl"
    shutil.copyfile(source, copy)
    os.chmod(copy, 0o600)
    digest = hashlib.sha256(copy.read_bytes()).digest()
    fixed = _fixed_overhead(home, copy, sid)
    out = run / "compacted.jsonl"
    result = oc.index_fold(
        copy, out, run / "archive",
        ceiling_tokens=fixed + _CONVERSATION_CEILING,
        fixed_overhead_tokens=fixed,
        harness={"harness_tokens": fixed},
        pointer_source=str(source),
        pinned_uuids=oc.load_pins(sid),
        facts=oc.load_facts(sid),
    )
    report = result.report or {}
    if not result.ok:
        shutil.rmtree(run, ignore_errors=True)
        if result.reason == "no-elision-needed":
            return None, "not-needed"
        logger.warning("Offline compaction refused session=%s reason=%s", sid, result.reason)
        return None, "failed"
    if not settings.human_relocation_accepted(report) or report.get("identity_preserved") is not True:
        logger.warning("Offline compaction refused session=%s reason=human-words-or-identity", sid)
        return None, "failed"
    if hashlib.sha256(source.read_bytes()).digest() != digest:
        logger.warning("Offline compaction refused session=%s reason=source-changed", sid)
        return None, "failed"
    _drop_snapshots(out)
    new_sid = str(uuid.uuid4())
    installed = oc.install_as_session(out, source.parent, new_sid)
    records = _load_compacted(home)
    records[new_sid] = {"from": sid, "fixed": fixed, "bytes": installed.stat().st_size,
                        "kept": int(report.get("est_tokens_after") or 0),
                        "at": datetime.now(UTC).isoformat()}
    tmp = home / f"{_COMPACTED_FILE}.tmp"
    tmp.write_text(json.dumps(records, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(home / _COMPACTED_FILE)
    logger.info(
        "Offline compaction installed session=%s from=%s est_tokens %s -> %s ceiling_met=%s",
        new_sid, sid, report.get("est_tokens_before"), report.get("est_tokens_after"),
        report.get("ceiling_met"),
    )
    # The original session file stays; only old work directories are trimmed.
    for old in sorted(p for p in root.iterdir() if p.is_dir())[:-_KEEP_RUNS]:
        if not (old / "archive").exists():
            shutil.rmtree(old, ignore_errors=True)
    return new_sid, "done"


def _with_memory(orch: Orchestrator, request: AgentRequest) -> AgentRequest:
    """A compacted session does not restore the appended memory by itself.

    The CLI keeps whatever the first resume after compaction passes, so every
    turn on a compacted session passes MAINMEMORY again (later copies are
    ignored by the CLI, the first one wins).
    """
    home = orch._paths.sessions_path.parent
    if not request.resume_session or request.resume_session not in _load_compacted(home):
        return request
    from ductor_bot.workspace.loader import read_mainmemory

    memory = read_mainmemory(orch._paths)
    existing = request.append_system_prompt or ""
    if not memory.strip() or memory in existing:
        return request
    return replace(request, append_system_prompt=f"{memory}\n\n{existing}" if existing else memory)


def _carry_memory(orch: Orchestrator) -> None:
    service = orch._cli_service
    for name in ("execute", "execute_streaming"):
        original = getattr(service, name)

        async def wrapped(request: AgentRequest, *args: Any, _original: Any = original,
                          **kwargs: Any) -> Any:
            return await _original(_with_memory(orch, request), *args, **kwargs)

        setattr(service, name, wrapped)
_SUBSCRIPTION_CACHE_SOURCE = "https://x.com/thsottiaux/status/2112712984644784534"
_SUBSCRIPTION_CACHE_EFFECTIVE = 1792545002.0  # 2026-10-21T01:10:02Z
_SUBSCRIPTION_ROUTE_ENV = frozenset({
    "OPENAI_BASE_URL", "OPENAI_API_BASE", "OPENAI_API_KEY", "CODEX_API_KEY",
    "CHATGPT_BASE_URL", "CODEX_CHATGPT_BASE_URL", "CODEX_BASE_URL", "AZURE_OPENAI_ENDPOINT",
})


@dataclass(frozen=True, slots=True)
class IdleCompactSettings:
    enabled: bool = True
    claude_idle_minutes: float = 55.0
    claude_cache_minutes: float = 60.0
    codex_idle_minutes: float = 25.0
    codex_cache_minutes: float = 30.0
    antigravity_idle_minutes: float = 55.0
    antigravity_cache_minutes: float = 60.0
    tick_seconds: float = 60.0
    timeout_seconds: float = 900.0

    @classmethod
    def load(cls, config_path: Path) -> IdleCompactSettings:
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8")).get("idle_compaction")
        except (OSError, ValueError):
            raw = None
        if not isinstance(raw, dict):
            return cls()
        values: dict[str, Any] = {}
        for name in cls.__dataclass_fields__:
            if name in raw:
                values[name] = bool(raw[name]) if name == "enabled" else float(raw[name])
        return cls(**values)

    def window(self, provider: str, model: str = "unknown") -> tuple[float, float] | None:
        """Return (compact_after, cache_expires) in seconds, or None if unsupported."""
        if provider == "claude":
            fallback = (self.claude_idle_minutes * 60, self.claude_cache_minutes * 60)
            policy_provider, endpoint = "anthropic", "anthropic-default"
        elif provider == "codex":
            fallback = (self.codex_idle_minutes * 60, self.codex_cache_minutes * 60)
            policy_provider, endpoint = "openai", "openai-codex-oauth"
        elif provider == "antigravity":
            fallback = (self.antigravity_idle_minutes * 60, self.antigravity_cache_minutes * 60)
            policy_provider, endpoint = "google", "antigravity"
        else:
            return None
        helper = Path(os.environ.get(
            "FLEET_CACHE_POLICY_HELPER", str(Path.home() / "HelmCortex/FORGE/bin/cache-policy")
        )).expanduser()
        policy = Path(os.environ.get(
            "FLEET_CACHE_POLICY_PATH",
            str(Path.home() / "HelmCortex/ROOTS/DotRoot/agent-session/centre/data/cache-policy.json"),
        )).expanduser()
        try:
            completed = subprocess.run(
                [str(helper), "resolve", "--policy", str(policy), "--harness", "ductor",
                 "--provider", policy_provider, "--endpoint", endpoint, "--model", model,
                 "--fallback-compact", str(int(fallback[0])),
                 "--fallback-cache", str(int(fallback[1]))],
                capture_output=True, text=True, timeout=5, check=True,
            )
            decision = json.loads(completed.stdout)
            return float(decision["compact_before_seconds"]), float(decision["cache_expires_seconds"])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            return fallback


class IdleCompactor:
    """Background loop that compacts idle main sessions per provider."""

    def __init__(self, orch: Orchestrator) -> None:
        self._orch = orch
        self._home = orch._paths.sessions_path.parent
        self._state_path = self._home / _STATE_FILE
        self._task: asyncio.Task[None] | None = None
        self._compacting: set[str] = set()

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        _carry_memory(self._orch)
        settings = self._settings()
        if not settings.enabled:
            logger.info("Idle compaction disabled in config")
            return
        self._task = asyncio.create_task(self._run())
        logger.info(
            "Idle compaction started (claude %.0fm/%.0fm, codex %.0fm/%.0fm, antigravity %.0fm/%.0fm)",
            settings.claude_idle_minutes,
            settings.claude_cache_minutes,
            settings.codex_idle_minutes,
            settings.codex_cache_minutes,
            settings.antigravity_idle_minutes,
            settings.antigravity_cache_minutes,
        )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    def _settings(self) -> IdleCompactSettings:
        return IdleCompactSettings.load(self._orch._paths.config_path)

    # -- state ----------------------------------------------------------------

    def _load_state(self) -> dict[str, str]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def _save_state(self, state: dict[str, str]) -> None:
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(self._state_path)

    # -- loop -----------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            settings = self._settings()
            await asyncio.sleep(settings.tick_seconds)
            if not settings.enabled:
                continue
            try:
                await self._tick(settings)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Idle compaction tick failed")

    async def _tick(self, settings: IdleCompactSettings) -> None:
        state = self._load_state()
        live_ids = set()
        for session in await self._orch._sessions.list_all():
            sid = session.session_id
            if not sid:
                continue
            live_ids.add(sid)
            if state.get(sid) == session.last_active:
                continue  # already compacted for this idle period
            if session.provider == "claude":
                conversation, why = await asyncio.to_thread(
                    _measure, self._home,
                    _project_dir(self._orch._paths.workspace) / f"{sid}.jsonl",
                    sid, session.model or "",
                )
                if why:
                    logger.info("Offline compaction due reason=%s session=%s", why, sid)
                    if await self._compact_locked(session, settings) != "deferred":
                        state[sid] = session.last_active
                    continue
            window = settings.window(session.provider, session.model or "unknown")
            if window is None:
                continue
            compact_after, cache_expires = window
            idle = (datetime.now(UTC) - datetime.fromisoformat(session.last_active)).total_seconds()
            if idle < compact_after:
                continue
            # Offline compaction costs no tokens, so Claude is still folded late.
            if idle >= cache_expires and session.provider != "claude":
                logger.info(
                    "Idle compaction skipped provider=%s session=%s reason=cache_expired idle=%ds",
                    session.provider,
                    sid,
                    int(idle),
                )
                state[sid] = session.last_active
                continue
            outcome = await self._compact_locked(session, settings)
            if outcome != "deferred":
                state[sid] = session.last_active
        stale = [sid for sid in state if sid not in live_ids]
        for sid in stale:
            del state[sid]
        self._save_state(state)

    async def _compact_locked(self, session: SessionData, settings: IdleCompactSettings) -> str:
        """Compact under the session lock and report what actually happened.

        ``deferred`` leaves the session unmarked so the next tick re-evaluates;
        ``done``, ``failed``, ``suppressed`` and ``replaced`` mark it so a
        failure or a refused subscription never retries on every tick.
        """
        orch = self._orch
        key = session.session_key
        if orch._lock_pool is None:
            return "deferred"
        if orch.is_chat_busy(key.chat_id, key.topic_id):
            logger.debug("Idle compaction deferred: chat busy session=%s", session.session_id)
            return "deferred"
        lock = orch._lock_pool.get(key.lock_key)
        if lock.locked():
            return "deferred"
        async with lock:
            current = await orch._sessions.get_active(key)
            if current is None or current.session_id != session.session_id:
                return "replaced"  # replaced or reset: nothing left to compact
            if current.last_active != session.last_active:
                return "deferred"  # a turn landed meanwhile; re-evaluate next tick
            logger.info(
                "Idle compaction start provider=%s session=%s model=%s",
                session.provider,
                session.session_id,
                session.model,
            )
            self._compacting.add(key.storage_key)
            try:
                if session.provider == "claude":
                    ok = await self._compact_claude(session, settings)
                elif session.provider == "antigravity":
                    ok = await self._compact_antigravity(session, settings)
                else:
                    ok = await self._compact_codex(session, settings)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Idle compaction failed session=%s", session.session_id)
                return "failed"  # do not retry a failing compaction every tick
            finally:
                self._compacting.discard(key.storage_key)
            logger.info(
                "Idle compaction %s provider=%s session=%s",
                ok, session.provider, session.session_id,
            )
            return ok

    # -- providers ------------------------------------------------------------

    async def _compact_claude(self, session: SessionData, settings: IdleCompactSettings) -> str:
        key = session.session_key
        source = _project_dir(self._orch._paths.workspace) / f"{session.session_id}.jsonl"
        if not source.is_file():
            logger.warning("Offline compaction: no transcript session=%s", session.session_id)
            return "failed"
        conversation, _ = await asyncio.to_thread(
            _measure, self._home, source, session.session_id, session.model or "")
        if conversation < _CONVERSATION_CEILING:
            logger.info(
                "Offline compaction skipped session=%s reason=conversation-under-floor tokens=%d floor=%d",
                session.session_id, conversation, _CONVERSATION_CEILING,
            )
            return "not-needed"
        new_sid, outcome = await asyncio.to_thread(
            _offline_fold, self._home, source, session.session_id)
        if new_sid is None:
            return outcome
        manager = self._orch._sessions
        async with manager._lock:
            sessions = await manager._load()
            current = sessions.get(key.storage_key)
            if current is None or current.session_id != session.session_id:
                return "replaced"
            current.session_id = new_sid
            await manager._save(sessions)
        return outcome

    async def _compact_antigravity(self, session: SessionData, settings: IdleCompactSettings) -> str:
        key = session.session_key
        request = AgentRequest(
            prompt="/compact",
            model_override=session.model or None,
            provider_override="antigravity",
            effort_override=session.reasoning_effort or None,
            chat_id=key.chat_id,
            topic_id=key.topic_id,
            transport=key.transport,
            process_label="idle-compact",
            resume_session=session.session_id,
            timeout_seconds=settings.timeout_seconds,
        )
        response = await self._orch._cli_service.execute(request)
        if response.is_error:
            logger.warning("Antigravity idle compaction error: %s", response.result[:200])
            return "failed"
        if response.session_id and response.session_id != session.session_id:
            logger.warning(
                "Antigravity idle compaction returned a new session id %s (kept %s)",
                response.session_id,
                session.session_id,
            )
        return "done"

    async def _compact_codex(self, session: SessionData, settings: IdleCompactSettings) -> str:
        cli = shutil.which("codex")
        if cli is None:
            logger.warning("Codex idle compaction skipped: codex CLI not on PATH")
            return "failed"
        client = _CodexAppServer(cli, str(self._orch._paths.workspace))
        try:
            await client.start()
            identity = await client.verified_subscription_identity()
            reason = "verified-subscription-cache-assurance" if identity is not None else "subscription-unverified"
            logger.info(
                "Idle compaction suppressed provider=codex session=%s reason=%s",
                session.session_id, reason,
            )
            return "suppressed"
        finally:
            await client.close()


class _CodexAppServer:
    """Minimal JSON-RPC client for one ``codex app-server`` compaction."""

    def __init__(self, cli: str, cwd: str) -> None:
        self._cli = cli
        self._cwd = cwd
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._notes: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._reader: asyncio.Task[None] | None = None
        self._environment: dict[str, str] | None = None

    async def start(self) -> None:
        self._environment = os.environ.copy()
        self._proc = await asyncio.create_subprocess_exec(
            self._cli,
            "app-server",
            cwd=self._cwd,
            env=self._environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=64 * 1024 * 1024,
        )
        self._reader = asyncio.create_task(self._read())
        await asyncio.wait_for(
            self.request(
                "initialize",
                {"clientInfo": {"name": "ductor-idle-compact", "title": "Ductor", "version": "1"}},
            ),
            60,
        )
        await self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

    async def verified_subscription_identity(self) -> dict[str, Any] | None:
        """Read metadata on this idle owner's connection; never refresh or run a turn."""
        proc, reader, environment = self._proc, self._reader, self._environment
        def same_connection() -> bool:
            return (proc is not None and self._proc is proc and proc.returncode is None
                    and reader is not None and self._reader is reader and not reader.done())
        async def read(method: str, params: dict[str, Any]) -> Any:
            if not same_connection():
                raise ValueError("idle management connection changed")
            result = await asyncio.wait_for(self.request(method, params), 5)
            if not same_connection():
                raise ValueError("idle management connection changed")
            return result
        try:
            if (environment is None or any(environment.get(k) for k in _SUBSCRIPTION_ROUTE_ENV)
                    or datetime.now(UTC).timestamp() < _SUBSCRIPTION_CACHE_EFFECTIVE):
                return None
            account = await read("account/read", {"refreshToken": False})
            config = await read("config/read", {"includeLayers": False, "cwd": self._cwd})
            limits = await read("account/rateLimits/read", {})
            if (not isinstance(account, dict) or account.get("requiresOpenaiAuth") is not True
                    or not isinstance(account.get("account"), dict)
                    or account["account"].get("type") != "chatgpt"):
                return None
            route = account.get("workspaceRouting")
            if (not isinstance(route, dict) or route.get("backendOrigin") != "https://chatgpt.com"
                    or not isinstance(route.get("chatgptAccountId"), str)
                    or not route["chatgptAccountId"] or not isinstance(limits, dict)
                    or limits.get("accountId") != route["chatgptAccountId"]):
                return None
            effective = config.get("config") if isinstance(config, dict) else None
            if not isinstance(effective, dict) or effective.get("model_provider") not in (None, "openai"):
                return None
            custom = effective.get("model_providers")
            if custom is not None and (not isinstance(custom, dict) or custom.get("openai") is not None):
                return None
            base = effective.get("chatgpt_base_url")
            # Native config/read materializes this default without an origin.
            origins = config.get("origins")
            if base is not None and (base != "https://chatgpt.com/backend-api/"
                    or not isinstance(origins, dict) or "chatgpt_base_url" in origins):
                return None
            if any(effective.get(k) is not None for k in ("base_url", "openai_base_url", "api_base", "api_key")):
                return None
            # Re-read auth after the other RPCs to refuse account/route switches.
            latest = await read("account/read", {"refreshToken": False})
            if (not isinstance(latest, dict) or latest.get("requiresOpenaiAuth") is not True
                    or latest.get("account") != account["account"]
                    or latest.get("workspaceRouting") != route):
                return None
            return {"account_key": hashlib.sha256(route["chatgptAccountId"].encode()).hexdigest(),
                    "auth_mode": "chatgpt", "endpoint_id": "openai-codex-oauth",
                    "backend_origin": "https://chatgpt.com", "source_url": _SUBSCRIPTION_CACHE_SOURCE,
                    "effective_at": _SUBSCRIPTION_CACHE_EFFECTIVE, "physical_expiry_known": False}
        except (OSError, ValueError, TypeError, RuntimeError, TimeoutError):
            return None

    async def _send(self, message: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write((json.dumps(message) + "\n").encode())
        await self._proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self._next_id += 1
        rid = self._next_id
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        return await future

    async def _read(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        while True:
            line = await self._proc.stdout.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "id" in message and "method" not in message:
                future = self._pending.pop(message["id"], None)
                if future is not None and not future.done():
                    if "error" in message:
                        future.set_exception(RuntimeError(str(message["error"])))
                    else:
                        future.set_result(message.get("result"))
            elif "id" in message and "method" in message:
                # A server request (approval, elicitation): compaction needs none.
                await self._send(
                    {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "declined"}}
                )
            else:
                await self._notes.put(message)
        for future in self._pending.values():
            if not future.done():
                future.set_exception(RuntimeError("codex app-server exited"))
        await self._notes.put({"method": "__eof__", "params": {}})

    async def wait_compaction(self, thread_id: str) -> bool:
        """Wait for the compaction turn's completion, not only the start ACK."""
        started = False
        turn_id: str | None = None
        while True:
            message = await self._notes.get()
            method = message.get("method", "")
            if method == "__eof__":
                return False
            params = message.get("params") or {}
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            if (params.get("threadId") or turn.get("threadId")) != thread_id:
                continue
            if method == "turn/started":
                started = True
                raw = params.get("turnId") or turn.get("id")
                turn_id = str(raw) if raw is not None else None
                continue
            if not started or method not in {"turn/completed", "turn/failed", "turn/interrupted"}:
                continue
            raw = params.get("turnId") or turn.get("id")
            if turn_id is not None and raw is not None and str(raw) != turn_id:
                continue
            error = params.get("error") or turn.get("error")
            status = params.get("status") or turn.get("status")
            if method != "turn/completed" or error or status in {"failed", "interrupted"}:
                logger.warning("Codex compaction turn ended method=%s status=%s error=%s", method, status, error)
                return False
            return True

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._proc.terminate()
            with contextlib.suppress(asyncio.TimeoutError, ProcessLookupError):
                await asyncio.wait_for(self._proc.wait(), 10)
            if self._proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    self._proc.kill()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader


def start_idle_compaction(orch: Orchestrator) -> IdleCompactor:
    compactor = IdleCompactor(orch)
    compactor.start()
    orch._idle_compactor = compactor  # type: ignore[attr-defined]
    return compactor


async def stop_idle_compaction(orch: Orchestrator) -> None:
    compactor = getattr(orch, "_idle_compactor", None)
    if compactor is not None:
        await compactor.stop()
