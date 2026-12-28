#!/usr/bin/env python3
"""claude-routing-watch -- bidirectional Claude Code routing watchdog.

Extends https://github.com/Francesco149/claude-routing-watch with:

  * a bidirectional per-session state machine (UNKNOWN / HEALTHY / DEGRADED)
    that reports HEALTHY->DEGRADED, DEGRADED->HEALTHY and initially-degraded
    sessions (UNKNOWN->DEGRADED), without duplicate notifications while a
    session stays in the same state, with exact degraded durations, and
    with sustained-recovery requirements (no single fast response, no
    ordinary compaction, no cold cache, no idle period ever counts);
  * model / effort / context-band aware thresholds (Opus 5.5 xhigh/high,
    Sonnet 5.5, Haiku 5.5, Opus 4.8, generic fallback), overridable via
    ~/.config/dotcortex/claude-routing-watch.json;
  * purely observational monitoring: the watcher and the PostToolUse/Stop
    hooks inject zero inference tokens, print nothing to Claude, never
    force compaction and never restart sessions;
  * an independent incremental JSONL watcher covering every transcript
    under the configured projects dirs (including subagent transcripts and
    sessions started before installation), byte-offset tracked, partial
    line / rotation / truncation safe, atomically persisted;
  * Telegram notifications routed through the existing channel bots,
    carrying routing telemetry metadata only (never transcript content);
  * cross-session / fleet correlation of simultaneous transitions;
  * byte-0 replay and an N-hour historical audit that never touch live
    state and never consume Claude quota.

Modes:
  claude-routing-watch watch [--interval 5]
  claude-routing-watch scan
  claude-routing-watch hook post-tool|stop      (purely observational)
  claude-routing-watch replay <transcript.jsonl> [--dry-run-notify]
  claude-routing-watch audit --recent 48 [--host Kikin] [--projects-dir D]
                             [--json PATH] [--markdown PATH]
  claude-routing-watch test-notify [--channel C] [--dry-run]
  claude-routing-watch check <transcript.jsonl> [...]   (upstream --check)
  claude-routing-watch --recent [48]                     (upstream --recent)

Python 3 standard library only.
"""

import argparse
import base64
import copy
import datetime
import fcntl
import glob
import hashlib
import json
import os
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
CONFIG_PATH = os.path.join(HOME, ".config", "dotcortex", "claude-routing-watch.json")
DEFAULT_STATE_DIR = os.path.join(HOME, ".local", "state", "claude-routing-watch")
DEFAULT_PROJECTS_DIR = os.path.join(HOME, ".claude", "projects")
DEFAULT_CHANNELS_DIR = os.path.join(HOME, ".claude", "channels")

UNKNOWN, HEALTHY, DEGRADED = "UNKNOWN", "HEALTHY", "DEGRADED"

# ---------------------------------------------------------------------------
# protobuf thinking-signature header parsing (from upstream routing_watch.py)
# ---------------------------------------------------------------------------

EXPECTED_SIG_PREFIX = [[1, "v", 36], [3, "v", 2], [7, "v", 1]]
EXPECTED_SIG_KINDS = {"thinking", "narration"}


def parse_ts(ts_s):
    if not ts_s:
        return None
    try:
        return datetime.datetime.fromisoformat(str(ts_s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def parse_pb(buf):
    i, n, out = 0, len(buf), []
    while i < n:
        tag = shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            val = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            out.append((fn, "v", val))
        elif wt == 2:
            ln = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            data = buf[i:i + ln]
            i += ln
            out.append((fn, "b", data))
        elif wt == 5:
            i += 4
        elif wt == 1:
            i += 8
        else:
            break
    return out


def sig_header(sig_b64):
    if not sig_b64:
        return None
    try:
        pad = sig_b64[:96]
        pad += "=" * ((4 - len(pad) % 4) % 4)
        raw = base64.b64decode(pad)
        for fn, wt, val in parse_pb(raw):
            if fn == 2 and wt == "b":
                for sfn, swt, sval in parse_pb(val):
                    if sfn == 1 and swt == "b":
                        hdr = []
                        for hfn, hwt, hval in parse_pb(sval):
                            if hwt == "v":
                                hdr.append([hfn, "v", hval])
                            elif hwt == "b":
                                hdr.append([hfn, "s", hval.decode("utf-8", errors="replace")])
                        return hdr
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# thresholds: default profiles by (model, effort) with context-band overrides
# ---------------------------------------------------------------------------

def _deep_merge(base, override):
    out = copy.deepcopy(base)
    if not isinstance(override, dict):
        return out
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def normalize_model(model):
    if not model:
        return "unknown"
    m = re.search(r"claude-(opus|sonnet|haiku)-(\d+)-(\d+)", model)
    if m:
        return "claude-%s-%s-%s" % (m.group(1), m.group(2), m.group(3))
    return model


def model_display_name(model):
    m = re.search(r"claude-(opus|sonnet|haiku)-(\d+)-(\d+)", model or "")
    if m:
        return "%s %s.%s" % (m.group(1).capitalize(), m.group(2), m.group(3))
    return model or "unknown"


def context_band(ctx):
    if ctx < 500_000:
        return "below_500k"
    if ctx < 700_000:
        return "500k_700k"
    if ctx < 1_000_000:
        return "700k_1m"
    return "above_1m"


GENERIC_PROFILE = {
    "signature_check": False,
    "expected_sig_prefix": EXPECTED_SIG_PREFIX,
    "sig_kinds": ["thinking", "narration"],
    "zero_think": {"window": 40, "min_turns": 25, "degraded_pct": 60.0},
    "think_depth": {"window": 40, "min_turns": 25, "degraded_max": 30},
    "think_tps": {"window": 20, "min_turns": 12, "healthy": 60.0, "degraded": 50.0},
    "wall_tps": {"window": 10, "min_turns": 5, "healthy": 80.0, "degraded": 55.0,
                 "min_ctx": 500_000, "min_duration_s": 4.0, "min_output_tokens": 100},
    "ttft": {
        "500k_700k": {"healthy": 3.5, "degraded": 5.0},
        "700k_1m": {"healthy": 4.0, "degraded": 6.0},
        "above_1m": {"healthy": 4.5, "degraded": 7.0},
        "consecutive": 4, "window": 12,
        "warm_min_ctx": 500_000, "warm_min_cache_read": 20_000,
        "warm_max_cache_create": 20_000, "warm_min_think_ms": 50,
    },
    "cache_wipe": {"min_prev_ctx": 50_000, "max_gap_min": 50.0, "ctx_ratio": 0.8},
    "drift_checks": True,
}


def default_profiles():
    """Baseline empirical fingerprints from SPEC.md (Opus 5.5 xhigh, from
    44.5 h / 28 sessions / 5,152 requests) plus model-aware defaults so
    non-Opus-xhigh models never false-alert on the signature prefix 20 vs
    36 or on their own normal thinking rates."""
    return {
        "claude-opus-5-5:xhigh": {
            "signature_check": True,
            "zero_think": {"window": 40, "min_turns": 25, "degraded_pct": 30.0},
            "think_depth": {"window": 40, "min_turns": 25, "degraded_max": 135},
            "think_tps": {"window": 20, "min_turns": 12, "healthy": 95.0, "degraded": 85.0},
            "wall_tps": {"window": 10, "min_turns": 5, "healthy": 100.0, "degraded": 78.0,
                         "min_ctx": 500_000, "min_duration_s": 4.0, "min_output_tokens": 100},
            "ttft": {
                "500k_700k": {"healthy": 2.0, "degraded": 2.8},
                "700k_1m": {"healthy": 2.35, "degraded": 3.2},
                "above_1m": {"healthy": 2.35, "degraded": 3.2},
                "consecutive": 4, "window": 12,
                "warm_min_ctx": 500_000, "warm_min_cache_read": 20_000,
                "warm_max_cache_create": 20_000, "warm_min_think_ms": 50,
            },
            "cache_wipe": {"min_prev_ctx": 50_000, "max_gap_min": 50.0, "ctx_ratio": 0.8},
        },
        "claude-opus-5-5:high": {
            "signature_check": True,
            "zero_think": {"window": 40, "min_turns": 25, "degraded_pct": 38.0},
            "think_depth": {"window": 40, "min_turns": 25, "degraded_max": 120},
            "think_tps": {"window": 20, "min_turns": 12, "healthy": 90.0, "degraded": 80.0},
            "wall_tps": {"window": 10, "min_turns": 5, "healthy": 95.0, "degraded": 70.0,
                         "min_ctx": 500_000, "min_duration_s": 4.0, "min_output_tokens": 100},
            "ttft": {
                "500k_700k": {"healthy": 2.2, "degraded": 3.0},
                "700k_1m": {"healthy": 2.5, "degraded": 3.4},
                "above_1m": {"healthy": 2.5, "degraded": 3.4},
                "consecutive": 4, "window": 12,
                "warm_min_ctx": 500_000, "warm_min_cache_read": 20_000,
                "warm_max_cache_create": 20_000, "warm_min_think_ms": 50,
            },
        },
        "claude-sonnet-5-5:*": {
            "signature_check": False,
            "zero_think": {"window": 40, "min_turns": 25, "degraded_pct": 55.0},
            "think_depth": {"window": 40, "min_turns": 25, "degraded_max": 25},
            "think_tps": {"window": 20, "min_turns": 12, "healthy": 95.0, "degraded": 75.0},
            "wall_tps": {"window": 10, "min_turns": 5, "healthy": 100.0, "degraded": 75.0,
                         "min_ctx": 500_000, "min_duration_s": 4.0, "min_output_tokens": 100},
            "ttft": {
                "500k_700k": {"healthy": 2.2, "degraded": 3.2},
                "700k_1m": {"healthy": 2.5, "degraded": 3.6},
                "above_1m": {"healthy": 2.5, "degraded": 3.6},
                "consecutive": 4, "window": 12,
                "warm_min_ctx": 500_000, "warm_min_cache_read": 20_000,
                "warm_max_cache_create": 20_000, "warm_min_think_ms": 50,
            },
        },
        "claude-haiku-5-5:*": {
            "signature_check": False,
            "zero_think": {"window": 40, "min_turns": 25, "degraded_pct": 60.0},
            "think_depth": {"window": 40, "min_turns": 25, "degraded_max": 15},
            "think_tps": {"window": 20, "min_turns": 12, "healthy": 110.0, "degraded": 75.0},
            "wall_tps": {"window": 10, "min_turns": 5, "healthy": 110.0, "degraded": 75.0,
                         "min_ctx": 500_000, "min_duration_s": 4.0, "min_output_tokens": 100},
            "ttft": {
                "500k_700k": {"healthy": 2.0, "degraded": 3.0},
                "700k_1m": {"healthy": 2.4, "degraded": 3.4},
                "above_1m": {"healthy": 2.4, "degraded": 3.4},
                "consecutive": 4, "window": 12,
                "warm_min_ctx": 500_000, "warm_min_cache_read": 20_000,
                "warm_max_cache_create": 20_000, "warm_min_think_ms": 50,
            },
        },
        "claude-opus-4-8:*": {
            "signature_check": False,
            "zero_think": {"window": 40, "min_turns": 25, "degraded_pct": 45.0},
            "think_depth": {"window": 40, "min_turns": 25, "degraded_max": 100},
            "think_tps": {"window": 20, "min_turns": 12, "healthy": 100.0, "degraded": 80.0},
            "wall_tps": {"window": 10, "min_turns": 5, "healthy": 100.0, "degraded": 75.0,
                         "min_ctx": 500_000, "min_duration_s": 4.0, "min_output_tokens": 100},
            "ttft": {
                "500k_700k": {"healthy": 2.2, "degraded": 3.2},
                "700k_1m": {"healthy": 2.6, "degraded": 3.8},
                "above_1m": {"healthy": 2.6, "degraded": 3.8},
                "consecutive": 4, "window": 12,
                "warm_min_ctx": 500_000, "warm_min_cache_read": 20_000,
                "warm_max_cache_create": 20_000, "warm_min_think_ms": 50,
            },
        },
    }


def resolve_profile(model, effort, band, config):
    """Thresholds by (model, effort, context_band): generic base, then the
    model:effort profile, then band-specific overrides, deep-merged. Config
    'profiles' entries use the same keys and win over the built-ins."""
    model = normalize_model(model)
    eff = effort or "*"
    prof = copy.deepcopy(GENERIC_PROFILE)
    table = dict(default_profiles())
    table.update(config.get("profiles") or {})
    for key in (
        "%s:%s" % (model, eff),
        "%s:*" % model,
        "%s:%s:%s" % (model, eff, band),
        "%s:*:%s" % (model, band),
    ):
        if key in table:
            prof = _deep_merge(prof, table[key])
    return prof


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

DEFAULT_AGENT_PATTERNS = [
    # (path fragment, agent name, channel or None for the fallback channel)
    ("FORGE-brain-auryn", "Auryn", "telegram-auryn"),
    ("FORGE-brain-haiku", "Haiku", "telegram-haiku"),
    ("telegram-fable", "Fable", "telegram-fable"),
    ("telegram-opus", "Opus", "telegram-opus"),
    ("ductor-workspace", "Honey Badger", None),
    ("honey-work/opus", "Honey Opus", None),
    ("honey-work/sonnet", "Honey Sonnet", None),
    ("honey-work/haiku", "Honey Haiku", None),
]


def default_config():
    return {
        "host": os.environ.get("CLAUDE_ROUTING_WATCH_HOST") or "unknown",
        "projects_dirs": [DEFAULT_PROJECTS_DIR],
        "channels_dir": DEFAULT_CHANNELS_DIR,
        "fallback_channel": "telegram",
        "state_dir": os.environ.get("CLAUDE_ROUTING_WATCH_STATE") or DEFAULT_STATE_DIR,
        "recovery_threshold": 3,
        "correlation_window_s": 300.0,
        "watch_interval_s": 5.0,
        "profiles": {},
        "agent_map": {},
        "notify": True,
    }


def load_config(path=None):
    cfg = default_config()
    path = os.path.expanduser(path or os.environ.get("CLAUDE_ROUTING_WATCH_CONFIG") or CONFIG_PATH)
    user = None
    try:
        with open(path, encoding="utf-8") as fh:
            user = json.load(fh)
    except Exception:
        user = None
    if isinstance(user, dict):
        for k, v in user.items():
            if k == "state_dir" and isinstance(v, str):
                cfg["state_dir"] = os.path.expanduser(v)
            elif k == "channels_dir" and isinstance(v, str):
                cfg["channels_dir"] = os.path.expanduser(v)
            elif k == "projects_dirs" and isinstance(v, list):
                cfg["projects_dirs"] = [os.path.expanduser(p) for p in v if isinstance(p, str)]
            elif k in cfg:
                cfg[k] = v
    return cfg


def update_config_file(path, updates, dry_run=False):
    """Installer helper: non-destructively merge `updates` into the JSON config."""
    path = os.path.expanduser(path)
    cfg = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    new = _deep_merge(cfg, updates)
    if dry_run:
        return new
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(new, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return new


# ---------------------------------------------------------------------------
# agent identity + Telegram channel resolution
# ---------------------------------------------------------------------------

def resolve_agent(path, config):
    """Resolve (agent, channel) from the transcript path: config agent_map,
    then the default pattern table, else the project directory basename."""
    p = str(path).replace(os.sep, "/")
    for frag, mapping in (config.get("agent_map") or {}).items():
        if frag in p:
            if isinstance(mapping, dict):
                return mapping.get("agent"), mapping.get("channel")
            return mapping, None
    for frag, agent, channel in DEFAULT_AGENT_PATTERNS:
        if frag in p:
            return agent, channel
    parts = [seg for seg in p.split("/") if seg]
    try:
        idx = parts.index("projects")
        project = parts[idx + 1] if idx + 1 < len(parts) else "unknown"
    except ValueError:
        project = parts[-2] if len(parts) >= 2 else "unknown"
    return project.lstrip("-"), None


def load_channel_credentials(channel, config):
    """TELEGRAM_BOT_TOKEN from <channels_dir>/<ch>/.env and chat id from
    <channels_dir>/<ch>/access.json allowFrom[0]. Falls back to the
    configured fallback channel so sessions without a dedicated bot still
    deliver. Returns (token, chat_id) or None."""
    channels_dir = config.get("channels_dir") or DEFAULT_CHANNELS_DIR
    candidates = []
    if channel:
        candidates.append(channel)
    fb = config.get("fallback_channel") or "telegram"
    if fb not in candidates:
        candidates.append(fb)
    for ch in candidates:
        base = os.path.join(channels_dir, ch)
        token = None
        try:
            with open(os.path.join(base, ".env"), encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line.startswith("TELEGRAM_BOT_TOKEN"):
                        token = line.split("=", 1)[1].strip().strip("'\"")
                        break
        except Exception:
            token = None
        chat_id = None
        try:
            with open(os.path.join(base, "access.json"), encoding="utf-8") as fh:
                acc = json.load(fh)
            allow = acc.get("allowFrom")
            if isinstance(allow, list) and allow:
                chat_id = str(allow[0])
        except Exception:
            chat_id = None
        if token and chat_id:
            return token, chat_id
    return None


def send_telegram(token, chat_id, text):
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token, data=data,
        headers={"User-Agent": "claude-routing-watch"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not body.get("ok"):
        raise RuntimeError("telegram sendMessage failed: %s" % body)
    return body


# ---------------------------------------------------------------------------
# local evidence log (telemetry metadata only, 0600)
# ---------------------------------------------------------------------------

def events_path(config):
    return os.path.join(config["state_dir"], "events.jsonl")


def append_event(transition, config):
    os.makedirs(config["state_dir"], exist_ok=True)
    path = events_path(config)
    rec = {
        "ts": transition["ts"],
        "recorded_at": time.time(),
        "kind": transition["kind"],
        "host": transition["host"],
        "session": transition["session"],
        "session_short": transition["session"][:8],
        "agent": transition["agent"],
        "channel": transition["channel"],
        "model": transition.get("model"),
        "effort": transition.get("effort"),
        "context": transition.get("ctx"),
        "ttft_before": transition.get("ttft_before"),
        "ttft_after": transition.get("ttft_after"),
        "evidence": transition.get("evidence"),
        "degraded_since": transition.get("degraded_since"),
        "duration_min": transition.get("duration_min"),
    }
    line = json.dumps(rec, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def recent_events(config, window_s=None, limit=400):
    window = window_s or config.get("correlation_window_s", 300.0)
    path = events_path(config)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.readlines()[-limit:]
    except Exception:
        return []
    now = time.time()
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        rec_ts = float(rec.get("recorded_at") or rec.get("ts") or 0)
        if now - rec_ts <= window + 60:
            out.append(rec)
    return out


# ---------------------------------------------------------------------------
# per-session bidirectional state machine
# ---------------------------------------------------------------------------

def fmt_utc(ts, with_date=False):
    if not ts:
        return "unknown"
    dt = datetime.datetime.fromtimestamp(float(ts), tz=datetime.timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC" if with_date else "%H:%M:%S UTC")


def fmt_duration(minutes):
    if minutes is None:
        return "unknown"
    if minutes < 1.0:
        return "<1 minute"
    return "%d minutes" % int(round(minutes))


def empty_state(path, sid):
    return {
        "path": path,
        "sid": sid,
        "offset": 0,
        "api_ts": {},
        "pending": {},
        "order": [],
        "prev_ctx": 0,
        "prev_ts": None,
        "first_model": None,
        "first_betas": None,
        "first_atis": None,
        "first_route": None,
        "warned": [],
        "windows": {
            "think_tokens": [],
            "tps": [],
            "wall_tps": [],
            "warm_ttft": {"500k_700k": [], "700k_1m": [], "above_1m": []},
        },
        "machine": {
            "state": UNKNOWN,
            "degraded_since": None,
            "healthy_streak": 0,
            "last_ttft": None,
            "last_healthy_ttft": None,
            "degraded_ttft": None,
            "degraded_evidence": None,
            "n_requests": 0,
        },
    }


class SessionWatch:
    """Incremental, byte-offset-tracked, bidirectional watcher for one
    transcript. Purely observational: never prompts Claude, never prints."""

    def __init__(self, path, sid, config, persist=True):
        self.path = path
        self.sid = sid or os.path.basename(path)
        self.config = config
        self.persist = persist
        self.agent, self.channel = resolve_agent(path, config)
        self.state = self._load_state()

    # -- persistence ------------------------------------------------------

    def _state_file(self):
        key = hashlib.sha256(self.path.encode("utf-8")).hexdigest()[:20]
        return os.path.join(self.config["state_dir"], "sessions", key + ".json")

    def _load_state(self):
        if not self.persist:
            return empty_state(self.path, self.sid)
        p = self._state_file()
        try:
            with open(p, encoding="utf-8") as fh:
                st = json.load(fh)
            if not isinstance(st, dict):
                raise ValueError("bad state")
            base = empty_state(self.path, self.sid)
            base.update(st)
            fresh = empty_state("", "")
            base["windows"] = _deep_merge(fresh["windows"], st.get("windows") or {})
            base["machine"] = _deep_merge(fresh["machine"], st.get("machine") or {})
            return base
        except Exception:
            return empty_state(self.path, self.sid)

    def save(self):
        if not self.persist:
            return
        os.makedirs(os.path.join(self.config["state_dir"], "sessions"), exist_ok=True)
        p = self._state_file()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, sort_keys=True)
        os.replace(tmp, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass

    # -- incremental line processing ---------------------------------------

    def process_incremental(self, finalize_all=False):
        """Read new complete lines; evaluate finalized requests; return the
        list of state transitions. Never prints, never prompts Claude."""
        transitions = []
        path = self.path
        st = self.state
        if not path or not os.path.isfile(path):
            return transitions
        size = os.path.getsize(path)
        if size < st["offset"]:
            st["offset"] = 0  # truncated / rotated transcript
        with open(path, "rb") as fh:
            fh.seek(st["offset"])
            raw = fh.read()
            st["offset"] = fh.tell()
        if raw and not raw.endswith(b"\n"):
            nl = raw.rfind(b"\n")
            if nl == -1:
                st["offset"] -= len(raw)  # only a partial line so far
                return transitions
            st["offset"] -= (len(raw) - nl - 1)
            raw = raw[:nl + 1]

        for line_b in raw.splitlines():
            if not line_b.strip():
                continue
            try:
                d = json.loads(line_b.decode("utf-8", errors="replace"))
            except Exception:
                continue
            self._handle_event(d, transitions)

        if finalize_all:
            self._flush_pending(transitions)
        return transitions

    def _flush_pending(self, transitions):
        st = self.state
        for rid in list(st["order"]):
            r = st["pending"].pop(rid, None)
            if r is not None:
                self._finalize_request(rid, r, transitions)
        st["order"] = []

    def _handle_event(self, d, transitions):
        st = self.state
        t = d.get("type")

        if t == "api-request":
            ts = parse_ts(d.get("timestamp"))
            rid = d.get("id")
            if rid and ts is not None:
                st["api_ts"][rid] = ts
                if len(st["api_ts"]) > 80:
                    for k in list(st["api_ts"].keys())[:-60]:
                        st["api_ts"].pop(k, None)
            betas = sorted((d.get("params") or {}).get("betas") or [])
            if betas:
                if st["first_betas"] is None:
                    st["first_betas"] = betas
                elif betas != st["first_betas"] and "drift:betas" not in st["warned"]:
                    st["warned"].append("drift:betas")
                    self._degrade("Mid-session beta-header change: +%s -%s" % (
                        sorted(set(betas) - set(st["first_betas"])),
                        sorted(set(st["first_betas"]) - set(betas))),
                        transitions, ts=ts)

        elif t == "atis-latch":
            atis = d.get("atis")
            if atis:
                if st["first_atis"] is None:
                    st["first_atis"] = atis
                elif atis != st["first_atis"] and "drift:atis" not in st["warned"]:
                    st["warned"].append("drift:atis")
                    self._degrade("Mid-session ATIS-latch change: %s -> %s"
                                  % (st["first_atis"], atis), transitions)

        elif t == "api-request-route":
            route = [d.get("provider"), d.get("credential")]
            ts = parse_ts(d.get("timestamp"))
            if "unrecorded" in route:
                pass  # restored after a compaction or a resume: no value, so no change
            elif st["first_route"] is None:
                st["first_route"] = route
            elif route != st["first_route"]:
                # Guard: resumed sessions latch ['unrecorded','unrecorded']
                # -> ['anthropic','login']; that is a resume, not drift.
                if (st["first_route"] == ["unrecorded", "unrecorded"]
                        and route in (["anthropic", "login"], ["anthropic", "oauth"])):
                    st["first_route"] = route
                elif "drift:route" not in st["warned"]:
                    st["warned"].append("drift:route")
                    self._degrade("Mid-session route change: %s -> %s"
                                  % (st["first_route"], route), transitions, ts=ts)

        elif t == "assistant":
            self._handle_assistant(d, transitions)

    def _handle_assistant(self, d, transitions):
        st = self.state
        m = d.get("message")
        if not isinstance(m, dict):
            return
        model = m.get("model")
        if not model or model == "<synthetic>":
            return
        # Answers rewritten by an offline compaction, or without usage at all,
        # hold no measurement. Counting them as zero thinking raised a false
        # alarm after every compaction.
        if "_offline_compaction_usage" in d or not isinstance(m.get("usage"), dict):
            self.state["unmeasured"] = self.state.get("unmeasured", 0) + 1
            return
        ts = parse_ts(d.get("timestamp"))
        effort = d.get("effort")
        rid = d.get("requestId") or d.get("uuid")
        if rid not in st["pending"]:
            # a new request id means every earlier pending request is complete;
            # flush it BEFORE evaluating drift on the new request
            self._flush_pending(transitions)
        drift_triggered = False

        req_model = d.get("requestedModel")
        if req_model and model != req_model:
            key = "drift:model_mismatch:%s" % model
            if key not in st["warned"]:
                st["warned"].append(key)
                drift_triggered = True
                self._degrade("Model mismatch: requested %s, got %s" % (req_model, model),
                              transitions, ts=ts, model=model, effort=effort)

        if st["first_model"] is None:
            st["first_model"] = model
        elif model != st["first_model"]:
            key = "drift:model_swap:%s" % model
            if key not in st["warned"]:
                st["warned"].append(key)
                drift_triggered = True
                self._degrade("Mid-session model swap: %s -> %s" % (st["first_model"], model),
                              transitions, ts=ts, model=model, effort=effort)

        u = m.get("usage") or {}
        for field, expected in (("speed", "standard"), ("service_tier", "standard"),
                                ("inference_geo", "global")):
            val = u.get(field)
            # "not_available" is the absence of a value (Haiku 4.5 always reports it)
            if val is not None and val != "not_available" and val != expected:
                key = "drift:%s:%s" % (field, val)
                if key not in st["warned"]:
                    st["warned"].append(key)
                    drift_triggered = True
                    self._degrade("Unusual usage.%s: %r (expected %r)"
                                  % (field, val, expected), transitions, ts=ts,
                                  model=model, effort=effort)
        if u.get("fallback_credit") is not None and "drift:fallback_credit" not in st["warned"]:
            st["warned"].append("drift:fallback_credit")
            drift_triggered = True
            self._degrade("Fallback credit triggered: %r" % (u.get("fallback_credit"),),
                          transitions, ts=ts, model=model, effort=effort)

        u_ctx = ((u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                 + (u.get("cache_creation_input_tokens") or 0))
        prof = resolve_profile(model, effort, context_band(u_ctx), self.config)

        for b in (m.get("content") or []):
            if isinstance(b, dict) and b.get("type") == "thinking" and b.get("signature"):
                hdr = sig_header(b["signature"])
                if hdr and prof.get("signature_check"):
                    ok = (len(hdr) == 4
                          and hdr[:3] == prof.get("expected_sig_prefix")
                          and hdr[3][0] == 8 and hdr[3][1] == "s"
                          and hdr[3][2] in set(prof.get("sig_kinds") or EXPECTED_SIG_KINDS))
                    if not ok:
                        key = "drift:sig_hdr:%s" % json.dumps(hdr)
                        if key not in st["warned"]:
                            st["warned"].append(key)
                            drift_triggered = True
                            self._degrade("Thinking signature header drift: %s "
                                          "(expected prefix %s)"
                                          % (hdr, prof.get("expected_sig_prefix")),
                                          transitions, ts=ts, model=model, effort=effort)
                break

        rid = d.get("requestId") or d.get("uuid")
        if rid not in st["pending"]:
            # a new request id means every earlier pending request is complete
            self._flush_pending(transitions)
            st["order"] = [rid]
            st["pending"][rid] = {
                "ref": d.get("requestRef"),
                "model": model,
                "effort": effort,
                "ts_first": ts,
                "ts_last": ts,
                "ft_ts": None,
                "ft_tms": None,
                "total_tms": 0,
                "tt": 0,
                "tt_known": False,
                "ot": 0,
                "cr": 0,
                "cc": 0,
                "ctx": 0,
                "diag": None,
                "had_drift": False,
            }
        r = st["pending"][rid]
        if drift_triggered:
            r["had_drift"] = True
        if ts is not None:
            if r["ts_first"] is None or ts < r["ts_first"]:
                r["ts_first"] = ts
            if r["ts_last"] is None or ts > r["ts_last"]:
                r["ts_last"] = ts
        if d.get("thinkingDurationMs") is not None:
            r["total_tms"] += d["thinkingDurationMs"]
            if r["ft_ts"] is None:
                r["ft_ts"] = ts
                r["ft_tms"] = d["thinkingDurationMs"]
        r["ot"] = max(r["ot"], u.get("output_tokens") or 0)
        r["cr"] = max(r["cr"], u.get("cache_read_input_tokens") or 0)
        r["cc"] = max(r["cc"], u.get("cache_creation_input_tokens") or 0)
        r["ctx"] = max(r["ctx"], u_ctx)
        thinking = (u.get("output_tokens_details") or {}).get("thinking_tokens")
        if thinking is not None:
            r["tt_known"] = True
            r["tt"] = max(r["tt"], thinking)
        diag = d.get("diagnostics") or m.get("diagnostics")
        if diag:
            r["diag"] = diag

    # -- request classification --------------------------------------------

    def _finalize_request(self, rid, r, transitions):
        st = self.state
        mac = st["machine"]
        mac["n_requests"] += 1
        ts = r["ts_last"] or r["ts_first"] or time.time()
        model = r["model"] or st["first_model"] or "unknown"
        effort = r["effort"]
        band = context_band(r["ctx"])
        prof = resolve_profile(model, effort, band, self.config)
        evidence = []
        metrics = {"ctx": r["ctx"], "model": normalize_model(model), "effort": effort,
                   "band": band, "ttft": None, "tps": None, "wall_tps": None}

        # -- strong: unexplained mid-session full prompt-cache wipe ------------
        prev_ctx, prev_ts = st["prev_ctx"], st["prev_ts"]
        cw = prof["cache_wipe"]
        if (prev_ctx >= cw["min_prev_ctx"] and prev_ts is not None
                and r["ts_first"] is not None):
            gap_min = (r["ts_first"] - prev_ts) / 60.0
            compaction = r["ctx"] < prev_ctx * 0.5  # ordinary compaction guard
            cold_cache = gap_min >= cw["max_gap_min"]  # cold cache / idle guard
            if (r["cr"] == 0 and r["cc"] >= prev_ctx * cw["ctx_ratio"]
                    and not compaction and not cold_cache):
                reason = None
                if isinstance(r["diag"], dict):
                    reason = r["diag"].get("cache_miss_reason")
                evidence.append(
                    "Unexplained full prompt-cache wipe mid-session "
                    "(cache_read=0, cache_create=%dk, prev_ctx=%dk, %.1fm gap%s)"
                    % (r["cc"] // 1000, prev_ctx // 1000, gap_min,
                       (", cache_miss_reason=%s" % reason) if reason else ""))

        if r["ctx"] > 0:
            st["prev_ctx"] = r["ctx"]
        if r["ts_last"] is not None:
            st["prev_ts"] = r["ts_last"]

        # -- warm TTFT (>= 500k ctx, cache hit, thinking observed) ------------
        req_start = st["api_ts"].get(r.get("ref"))
        tc = prof["ttft"]
        ttft = None
        if (req_start is not None and r["ft_ts"] is not None and r["ft_tms"] is not None
                and r["ft_tms"] >= tc.get("warm_min_think_ms", 50)
                and r["ctx"] >= tc.get("warm_min_ctx", 500_000)
                and r["cr"] >= tc.get("warm_min_cache_read", 20_000)
                and r["cc"] < tc.get("warm_max_cache_create", 20_000)):
            cand = (r["ft_ts"] - req_start) - (r["ft_tms"] / 1000.0)
            if -0.2 <= cand <= 120.0:
                ttft = round(cand, 3)
                wkey = band if band in st["windows"]["warm_ttft"] else "above_1m"
                w = st["windows"]["warm_ttft"][wkey]
                w.append(ttft)
                del w[:-tc.get("window", 12)]
                metrics["ttft"] = ttft
                thr = tc.get(band) or tc.get("above_1m") or {"healthy": 4.5, "degraded": 7.0}
                consec = tc.get("consecutive", 4)
                if len(w) >= consec and all(x >= thr["degraded"] for x in w[-consec:]):
                    evidence.append(
                        "Warm TTFT cliff at %s ctx: last %d warm TTFTs >= %.1fs "
                        "(median %.2fs vs healthy ~%.2fs)"
                        % (band, consec, thr["degraded"],
                           statistics.median(w[-consec:]), thr["healthy"]))
        if metrics["ttft"] is not None:
            mac["last_ttft"] = metrics["ttft"]

        # -- statistical: thinking throughput --------------------------------
        tps = None
        if r["total_tms"] >= 400 and r["tt"] >= 40:
            cand = r["tt"] / (r["total_tms"] / 1000.0)
            if 5.0 <= cand <= 500.0:
                tps = round(cand, 1)
                cfg = prof["think_tps"]
                st["windows"]["tps"].append(tps)
                del st["windows"]["tps"][:-cfg["window"]]
                metrics["tps"] = tps
                if len(st["windows"]["tps"]) >= cfg["min_turns"]:
                    med = statistics.median(st["windows"]["tps"][-cfg["min_turns"]:])
                    if med <= cfg["degraded"]:
                        evidence.append(
                            "Thinking throughput drop: rolling %d-turn median %.1f tok/s "
                            "<= %.1f tok/s threshold"
                            % (cfg["min_turns"], med, cfg["degraded"]))

        # -- statistical: wall-clock throughput above 500k ---------------------
        wall_tps = None
        wc = prof["wall_tps"]
        if (r["ctx"] > wc.get("min_ctx", 500_000) and r["ts_first"] is not None
                and r["ts_last"] is not None):
            dur = r["ts_last"] - r["ts_first"]
            if dur >= wc.get("min_duration_s", 4.0) and r["ot"] >= wc.get("min_output_tokens", 100):
                wall_tps = round(r["ot"] / dur, 1)
                st["windows"]["wall_tps"].append(wall_tps)
                del st["windows"]["wall_tps"][:-wc["window"]]
                metrics["wall_tps"] = wall_tps
                if len(st["windows"]["wall_tps"]) >= wc["min_turns"]:
                    med = statistics.median(st["windows"]["wall_tps"][-wc["min_turns"]:])
                    if med <= wc["degraded"]:
                        evidence.append(
                            "Wall-clock throughput drop above 500k ctx: rolling median "
                            "%.1f tok/s <= %.1f tok/s threshold" % (med, wc["degraded"]))

        # -- statistical: zero-thinking rate + thinking depth (works < 500k) --
        zc = prof["zero_think"]
        dc = prof["think_depth"]
        if r.get("tt_known", True):  # unknown is not zero
            st["windows"]["think_tokens"].append(r["tt"])
        del st["windows"]["think_tokens"][:-max(zc["window"], dc["window"])]
        win = st["windows"]["think_tokens"][-zc["window"]:]
        if len(win) >= zc["min_turns"]:
            zero_pct = 100.0 * sum(1 for x in win if x == 0) / len(win)
            if zero_pct >= zc["degraded_pct"]:
                evidence.append(
                    "Zero-thinking spike: %.0f%% of last %d turns had 0 thinking tokens "
                    "(>= %.0f%% threshold)" % (zero_pct, len(win), zc["degraded_pct"]))
                metrics["zero_think_pct"] = round(zero_pct, 1)
            med_tt = statistics.median(win)
            if med_tt <= dc["degraded_max"]:
                evidence.append(
                    "Thinking depth drop: median %.0f thinking tokens over last %d turns "
                    "(<= %d threshold)" % (med_tt, len(win), dc["degraded_max"]))
                metrics["median_think_tokens"] = med_tt

        # -- healthy classification (drives the recovery streak) -------------
        healthy = not evidence
        if healthy:
            ttft_thr = tc.get(band) or tc.get("above_1m")
            if metrics["ttft"] is not None and ttft_thr and metrics["ttft"] > ttft_thr["healthy"]:
                healthy = False
            if tps is not None and tps < prof["think_tps"]["healthy"]:
                healthy = False
            if wall_tps is not None and wall_tps < wc["healthy"]:
                healthy = False
            if r["tt"] <= 0:
                healthy = False  # a zero-think turn is not health evidence
            if metrics["ttft"] is None and tps is None and wall_tps is None:
                healthy = False  # no positive signal at all -> neutral
        if healthy and metrics["ttft"] is not None:
            mac["last_healthy_ttft"] = metrics["ttft"]

        # -- apply to the state machine ----------------------------------------
        if evidence:
            self._degrade(evidence, transitions, ts=ts, metrics=metrics,
                          model=model, effort=effort)
        elif r.get("had_drift"):
            mac["healthy_streak"] = 0
        elif healthy:
            mac["healthy_streak"] += 1
            if mac["state"] == DEGRADED:
                if mac["healthy_streak"] >= self.config.get("recovery_threshold", 3):
                    self._recover(transitions, ts=ts, metrics=metrics,
                                  model=model, effort=effort)
            elif mac["state"] == UNKNOWN and mac["healthy_streak"] >= 1:
                mac["state"] = HEALTHY  # silent: UNKNOWN -> HEALTHY is not notified
        # neutral observations leave the streak and the state untouched

    # -- state machine -------------------------------------------------------

    def _degrade(self, evidence, transitions, ts=None, metrics=None, model=None,
                 effort=None):
        mac = self.state["machine"]
        ts = ts or time.time()
        ev_list = [evidence] if isinstance(evidence, str) else list(evidence or [])
        if mac["state"] == DEGRADED:
            mac["healthy_streak"] = 0
            return
        prev = mac["state"]
        mac["state"] = DEGRADED
        mac["degraded_since"] = ts
        mac["healthy_streak"] = 0
        mac["degraded_ttft"] = (metrics or {}).get("ttft") or mac.get("last_ttft")
        mac["degraded_evidence"] = ev_list
        transitions.append(self._transition("degraded", prev, ts, metrics, model,
                                            effort, ev_list))

    def _recover(self, transitions, ts=None, metrics=None, model=None, effort=None):
        mac = self.state["machine"]
        ts = ts or time.time()
        prev = mac["state"]
        duration = None
        if mac["degraded_since"] is not None:
            duration = max(0.0, (ts - mac["degraded_since"]) / 60.0)
        mac["state"] = HEALTHY
        mac["healthy_streak"] = 0
        mac["degraded_since"] = None
        transitions.append(self._transition("recovered", prev, ts, metrics, model,
                                           effort, None, duration))

    def _transition(self, kind, prev, ts, metrics, model, effort, evidence, duration=None):
        mac = self.state["machine"]
        metrics = metrics or {}
        if kind == "degraded":
            ttft_before = mac.get("last_healthy_ttft")
            ttft_after = metrics.get("ttft") or mac.get("last_ttft")
        else:
            ttft_before = mac.get("degraded_ttft")
            ttft_after = metrics.get("ttft") or mac.get("last_healthy_ttft")
        return {
            "kind": kind,
            "from": prev,
            "to": DEGRADED if kind == "degraded" else HEALTHY,
            "ts": ts,
            "host": self.config.get("host", "unknown"),
            "session": self.sid,
            "path": self.path,
            "agent": self.agent,
            "channel": self.channel or self.config.get("fallback_channel"),
            "model": normalize_model(model or "unknown"),
            "effort": effort,
            "ctx": metrics.get("ctx"),
            "band": metrics.get("band"),
            "tps": metrics.get("tps"),
            "wall_tps": metrics.get("wall_tps"),
            "ttft_before": ttft_before,
            "ttft_after": ttft_after,
            "evidence": evidence,
            "degraded_since": ts if kind == "degraded" else mac.get("degraded_since"),
            "duration_min": duration,
        }


# ---------------------------------------------------------------------------
# message rendering + dispatch
# ---------------------------------------------------------------------------

def render_message(t):
    """Telegram text: routing telemetry metadata ONLY (never transcript
    content). Matches SPEC.md section 4."""
    sid_short = (t.get("session") or "")[:8]
    model = model_display_name(t.get("model"))
    effort = t.get("effort") or "default"
    lines = []
    if t["kind"] == "degraded":
        lines.append("\U0001F534 CLAUDE ROUTING DEGRADED")
    else:
        lines.append("\U0001F7E2 CLAUDE ROUTING RECOVERED")
    lines.append("Host: %s" % t.get("host", "unknown"))
    lines.append("Agent: %s" % t.get("agent", "unknown"))
    lines.append('Session: "%s"' % sid_short)
    lines.append("Model: %s \u00b7 %s" % (model, effort))
    if t.get("ctx"):
        lines.append("Context: %dk" % (t["ctx"] // 1000))
    if t.get("ttft_before") is not None and t.get("ttft_after") is not None:
        lines.append("Warm TTFT: %.2fs \u2192 %.2fs" % (t["ttft_before"], t["ttft_after"]))
    if t["kind"] == "degraded":
        lines.append("Evidence: %s" % ("; ".join(t.get("evidence")
                                                 or ["degraded routing fingerprints"])))
        lines.append("Detected: %s" % fmt_utc(t.get("ts")))
    else:
        lines.append("Evidence: Healthy latency and thinking throughput restored")
        lines.append("Degraded duration: %s" % fmt_duration(t.get("duration_min")))
    if t.get("correlated"):
        lines.append("Correlated: %s" % t["correlated"])
    return "\n".join(lines)


def _correlation_summary(t, others, window):
    parts = []
    for o in others[:4]:
        parts.append('%s "%s" %s at %s' % (o.get("agent", "unknown"),
                                          (o.get("session") or "")[:8],
                                          o.get("kind", "transition"),
                                          fmt_utc(o.get("ts"))))
    if len(others) > 4:
        parts.append("+%d more" % (len(others) - 4))
    return "%d other session(s) transitioned within %ds: %s" % (
        len(others), int(window), ", ".join(parts))


def dispatch(transitions, config, dry_run=False, log_events=True):
    """Log evidence, correlate, render and (unless dry-run) send Telegram
    notifications. Returns the list of rendered messages in ts order."""
    if not transitions:
        return []
    window = config.get("correlation_window_s", 300.0)
    by_ts = sorted(transitions, key=lambda t: t.get("ts") or 0)
    for t in by_ts:
        others = [o for o in by_ts
                  if o is not t and o.get("session") != t.get("session")
                  and abs((o.get("ts") or 0) - (t.get("ts") or 0)) <= window]
        if not others and log_events:
            ev = recent_events(config, window_s=window)
            others = [e for e in ev
                      if e.get("session") and e.get("session") != t.get("session")
                      and abs(float(e.get("ts") or 0) - (t.get("ts") or 0)) <= window]
        if others:
            t["correlated"] = _correlation_summary(t, others, window)
    if log_events:
        for t in by_ts:
            append_event(t, config)
    max_age = config.get("max_alert_age_s", 1800)
    now_ts = time.time()
    messages = []
    for t in by_ts:
        text = render_message(t)
        if dry_run or not config.get("notify", True):
            messages.append(text)
            continue
        if max_age is not None and t.get("ts") is not None and (now_ts - float(t["ts"])) > float(max_age):
            continue
        creds = load_channel_credentials(t.get("channel"), config)
        if not creds:
            sys.stderr.write("[claude-routing-watch] no Telegram credentials for "
                             "channel %r; alert kept in local events log only\n"
                             % (t.get("channel"),))
            messages.append(text)
            continue
        try:
            send_telegram(creds[0], creds[1], text)
            t["sent"] = True
        except Exception as e:
            sys.stderr.write("[claude-routing-watch] telegram send failed: %s\n" % e)
        messages.append(text)
    return messages


# ---------------------------------------------------------------------------
# transcript discovery + modes
# ---------------------------------------------------------------------------

def discover_transcripts(config, projects_dir=None):
    """All JSONL transcripts under the configured projects dirs, including
    nested subagent/subordinate transcripts."""
    roots = [projects_dir] if projects_dir else (
        config.get("projects_dirs") or [DEFAULT_PROJECTS_DIR])
    found = []
    for root in roots:
        root = os.path.expanduser(root)
        for pat in (os.path.join(root, "*", "*.jsonl"),
                    os.path.join(root, "*", "*", "*.jsonl")):
            found.extend(glob.glob(pat))
    return sorted(set(found))


def session_id_for(path):
    base = os.path.basename(path)
    return base[:-len(".jsonl")] if base.endswith(".jsonl") else base


def _filter_initial_transitions(path, watch, raw_transitions, config):
    """On first-ever discovery of a transcript (offset was 0), baseline
    silently without replaying historical spam. Emit at most ONE transition
    (the current DEGRADED state) only if the transcript is actively live."""
    active_window = config.get("initial_active_window_s", 3600)
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return []
    if active_window is not None and age > float(active_window):
        return []
    if watch.state["machine"]["state"] != DEGRADED:
        return []
    degraded = [t for t in raw_transitions if t.get("kind") == "degraded"]
    return [degraded[-1]] if degraded else []


def run_scan(config, dry_run=False, projects_dir=None):
    """One incremental pass over every discovered transcript (covers live
    sessions that have not loaded hooks and sessions started before
    installation). Newly discovered transcripts are baselined silently so
    historical anomalies never spam Telegram."""
    transitions = []
    active_window = config.get("initial_active_window_s", 3600)
    now_ts = time.time()
    for path in discover_transcripts(config, projects_dir):
        watch = SessionWatch(path, session_id_for(path), config)
        was_new = (watch.state.get("offset", 0) == 0)
        if was_new and active_window is not None:
            try:
                if (now_ts - os.path.getmtime(path)) > float(active_window):
                    # Archived/inactive transcript: bookmark EOF silently
                    watch.state["offset"] = os.path.getsize(path)
                    watch.save()
                    continue
            except OSError:
                continue
        raw = watch.process_incremental(finalize_all=False)
        watch.save()
        if was_new:
            transitions.extend(_filter_initial_transitions(path, watch, raw, config))
        else:
            transitions.extend(raw)
    messages = dispatch(transitions, config, dry_run=dry_run)
    return transitions, messages


def run_watch(config, interval=None):
    """Long-running loop; single instance enforced with flock on a lock file,
    so the @reboot + per-minute cron entries can keep it alive safely."""
    state_dir = config["state_dir"]
    os.makedirs(state_dir, exist_ok=True)
    lock_path = os.path.join(state_dir, "watch.lock")
    lock_fh = open(lock_path, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.stderr.write("[claude-routing-watch] another watcher instance holds %s; "
                         "exiting\n" % lock_path)
        return 0
    lock_fh.write("%d\n" % os.getpid())
    lock_fh.flush()
    interval = float(interval or config.get("watch_interval_s", 5.0))
    sys.stderr.write("[claude-routing-watch] watching (interval %.1fs, state %s)\n"
                     % (interval, state_dir))
    try:
        while True:
            try:
                run_scan(config)
            except Exception as e:
                sys.stderr.write("[claude-routing-watch] scan error: %s\n" % e)
            time.sleep(max(0.5, interval))
    except KeyboardInterrupt:
        return 0


def run_hook(mode, config):
    """Purely observational PostToolUse/Stop hook: reads the hook payload,
    updates the session incrementally, notifies on transition, prints
    NOTHING to Claude (0 tokens injected)."""
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    path = payload.get("transcript_path")
    if not path or not os.path.isfile(path):
        return 0
    sid = payload.get("session_id") or session_id_for(path)
    watch = SessionWatch(path, sid, config)
    was_new = (watch.state.get("offset", 0) == 0)
    raw = watch.process_incremental(finalize_all=(mode == "stop"))
    watch.save()
    transitions = (_filter_initial_transitions(path, watch, raw, config)
                   if was_new else raw)
    dispatch(transitions, config, dry_run=False)
    return 0


def run_replay(path, config, dry_run_notify=False):
    """Byte-0 replay through the bidirectional state machine: no live state,
    no events log, no Telegram, no quota."""
    watch = SessionWatch(path, session_id_for(path), config, persist=False)
    transitions = watch.process_incremental(finalize_all=True)
    agent, channel = resolve_agent(path, config)
    print("Replay: %s" % path)
    print("  agent=%s channel=%s requests=%d transitions=%d"
          % (agent, channel or config.get("fallback_channel"),
             watch.state["machine"]["n_requests"], len(transitions)))
    messages = dispatch(transitions, config, dry_run=True, log_events=False)
    for t, msg in zip(sorted(transitions, key=lambda x: x["ts"]), messages):
        print("  %s -> %s at %s" % (t["from"], t["to"], fmt_utc(t["ts"], with_date=True)))
        for line in msg.splitlines():
            print("    | %s" % line)
    return transitions, messages


_COMMIT_RE = re.compile(r"commit\s+([0-9a-f]{7,40})", re.IGNORECASE)


def _collect_review_commits(path, degraded_intervals, limit=10):
    """Commit ids recorded in assistant text while the session was degraded.
    Stays entirely in the local report (never transmitted)."""
    if not degraded_intervals:
        return []
    shas = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") != "assistant":
                    continue
                ts = parse_ts(d.get("timestamp"))
                if ts is None or not any(a <= ts <= b for a, b in degraded_intervals):
                    continue
                m = d.get("message") or {}
                for b in (m.get("content") or []):
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                        for sha in _COMMIT_RE.findall(b["text"]):
                            if sha not in shas:
                                shas.append(sha)
                            if len(shas) >= limit:
                                return shas
    except Exception:
        pass
    return shas


def run_audit(config, hours=48.0, host=None, projects_dir=None,
              json_path=None, md_path=None):
    """Read-only historical audit: fresh in-memory replays, no live state,
    no events log, no notifications, no quota."""
    if host:
        config = dict(config)
        config["host"] = host
    cutoff = time.time() - float(hours) * 3600.0
    files = [p for p in discover_transcripts(config, projects_dir)
             if os.path.getmtime(p) >= cutoff]
    files.sort(key=lambda p: os.path.getmtime(p))
    sessions = []
    all_transitions = []
    for path in files:
        watch = SessionWatch(path, session_id_for(path), config, persist=False)
        transitions = watch.process_incremental(finalize_all=True)
        if not watch.state["machine"]["n_requests"]:
            continue
        agent, channel = resolve_agent(path, config)
        now_ts = time.time()
        intervals = []
        degraded_time = 0.0
        since = None
        for t in sorted(transitions, key=lambda x: x["ts"]):
            if t["kind"] == "degraded":
                since = t["ts"]
            elif t["kind"] == "recovered" and since is not None:
                if t["ts"] >= cutoff:
                    clamped_start = max(since, cutoff)
                    intervals.append((clamped_start, t["ts"]))
                    degraded_time += max(0.0, (t["ts"] - clamped_start) / 60.0)
                since = None
        last_ts = watch.state.get("prev_ts") or max((t["ts"] for t in transitions), default=None) or now_ts
        ongoing = since is not None
        if ongoing and last_ts >= cutoff:
            clamped_start = max(since, cutoff)
            end = max(clamped_start, min(last_ts, now_ts))
            intervals.append((clamped_start, end))
            degraded_time += max(0.0, (end - clamped_start) / 60.0)
        win_transitions = [t for t in sorted(transitions, key=lambda x: x["ts"])
                           if (t.get("ts") or 0) >= cutoff]
        sessions.append({
            "path": path,
            "session": session_id_for(path),
            "agent": agent,
            "channel": channel or config.get("fallback_channel"),
            "host": config.get("host"),
            "requests": watch.state["machine"]["n_requests"],
            "transitions": [{
                "kind": t["kind"], "from": t["from"], "to": t["to"],
                "ts": t["ts"], "time_utc": fmt_utc(t["ts"], with_date=True),
                "model": t.get("model"), "effort": t.get("effort"),
                "context": t.get("ctx"), "ttft_before": t.get("ttft_before"),
                "ttft_after": t.get("ttft_after"),
                "evidence": t.get("evidence"),
                "degraded_since": t.get("degraded_since"),
                "duration_min": t.get("duration_min"),
            } for t in win_transitions],
            "degraded_minutes": round(degraded_time, 1),
            "degraded_ongoing": ongoing,
            "review_commits": _collect_review_commits(path, intervals),
        })
        all_transitions.extend(win_transitions)

    # fleet-wide correlation: transitions from different sessions within window
    window = config.get("correlation_window_s", 300.0)
    correlated = []
    by_ts = sorted(all_transitions, key=lambda t: t.get("ts") or 0)
    for i, t in enumerate(by_ts):
        others = [o for o in by_ts[i + 1:]
                  if o.get("session") != t.get("session")
                  and (o.get("ts") or 0) - (t.get("ts") or 0) <= window]
        if others:
            correlated.append({
                "ts": t["ts"], "time_utc": fmt_utc(t["ts"], with_date=True),
                "session": t["session"], "agent": t["agent"], "kind": t["kind"],
                "with": [{"session": o["session"], "agent": o["agent"],
                          "kind": o["kind"]} for o in others],
            })

    report = {
        "tool": "claude-routing-watch",
        "generated_at": fmt_utc(time.time(), with_date=True),
        "host": config.get("host"),
        "window_hours": hours,
        "window_from": fmt_utc(cutoff, with_date=True),
        "window_to": fmt_utc(time.time(), with_date=True),
        "projects_dirs": config.get("projects_dirs"),
        "sessions_scanned": len(sessions),
        "requests_analyzed": sum(s["requests"] for s in sessions),
        "sessions_affected": sum(1 for s in sessions if s["transitions"]),
        "total_degraded_minutes": round(sum(s["degraded_minutes"] for s in sessions), 1),
        "correlated_transitions": correlated,
        "sessions": sessions,
    }

    md = _audit_markdown(report)
    if md_path:
        os.makedirs(os.path.dirname(os.path.abspath(md_path)), exist_ok=True)
        with open(md_path, "w", encoding="utf-8") as fh:
            fh.write(md)
    if json_path:
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
            fh.write("\n")
    if not md_path:
        print(md)
    return report


def _audit_markdown(rep):
    out = []
    out.append("# Claude Routing Audit - %s" % rep["host"])
    out.append("")
    out.append("Generated: %s" % rep["generated_at"])
    out.append("Window: last %g hours (%s -> %s)" % (
        rep["window_hours"], rep["window_from"], rep["window_to"]))
    out.append("")
    out.append("## Summary")
    out.append("")
    out.append("| Metric | Value |")
    out.append("|---|---|")
    out.append("| Sessions scanned | %d |" % rep["sessions_scanned"])
    out.append("| Requests analyzed | %d |" % rep["requests_analyzed"])
    out.append("| Sessions with routing transitions | %d |" % rep["sessions_affected"])
    out.append("| Total time under degraded routing | %.1f minutes |"
               % rep["total_degraded_minutes"])
    out.append("| Correlated fleet-wide transitions | %d |"
               % len(rep["correlated_transitions"]))
    out.append("")
    if not rep["sessions"]:
        out.append("No transcripts found in the audit window.")
        return "\n".join(out) + "\n"
    affected = [s for s in rep["sessions"] if s["transitions"]]
    out.append("## Affected sessions")
    out.append("")
    for s in affected:
        out.append("### %s - session \"%s\"" % (s["agent"], s["session"][:8]))
        out.append("")
        out.append("- Transcript: `%s`" % s["path"])
        out.append("- Requests: %d" % s["requests"])
        out.append("- Time under degraded routing: %.1f minutes%s"
                   % (s["degraded_minutes"],
                      " (ongoing at end of transcript)" if s["degraded_ongoing"] else ""))
        for t in s["transitions"]:
            if t["kind"] == "degraded":
                out.append("- **DEGRADED** at %s (%s -> %s), model %s%s" % (
                    t["time_utc"], t["from"], t["to"],
                    model_display_name(t.get("model")),
                    (" \u00b7 %s" % t["effort"]) if t.get("effort") else ""))
                for ev in (t["evidence"] or []):
                    out.append("  - Evidence: %s" % ev)
            else:
                out.append("- **RECOVERED** at %s (%s -> %s), degraded duration %s"
                           % (t["time_utc"], t["from"], t["to"],
                              fmt_duration(t["duration_min"])))
        if s["review_commits"]:
            out.append("- Commits made while degraded (review candidates): %s"
                       % ", ".join(s["review_commits"]))
        out.append("")
    if rep["correlated_transitions"]:
        out.append("## Correlated fleet-wide transitions")
        out.append("")
        for c in rep["correlated_transitions"]:
            out.append("- %s: %s \"%s\" %s, together with %s" % (
                c["time_utc"], c["agent"], c["session"][:8], c["kind"],
                ", ".join('%s "%s" %s' % (o["agent"], o["session"][:8], o["kind"])
                          for o in c["with"])))
        out.append("")
    healthy = [s for s in rep["sessions"] if not s["transitions"]]
    if healthy:
        out.append("## Sessions with no routing anomalies")
        out.append("")
        for s in healthy:
            out.append("- %s - \"%s\" (%d requests)"
                       % (s["agent"], s["session"][:8], s["requests"]))
        out.append("")
    return "\n".join(out) + "\n"


def run_test_notify(config, channel=None, dry_run=False):
    host = config.get("host", "unknown")
    text = ("\U0001F7E1 CLAUDE ROUTING WATCHDOG TEST\n"
            "Host: %s\n"
            "This is a test notification from claude-routing-watch. No action needed - "
            "if you can read this, degradation and recovery alerts will reach this chat."
            % host)
    if dry_run:
        print(text)
        return text
    creds = load_channel_credentials(channel, config)
    if not creds:
        print("No Telegram credentials found for channel %r (fallback %r)."
              % (channel, config.get("fallback_channel")))
        return None
    send_telegram(creds[0], creds[1], text)
    print("Test notification sent via channel %r (chat_id %r)."
          % (channel or config.get("fallback_channel"), creds[1]))
    return text


# ---------------------------------------------------------------------------
# upstream-compatible check mode
# ---------------------------------------------------------------------------

def run_check(paths, config):
    for p in paths:
        watch = SessionWatch(p, session_id_for(p), config, persist=False)
        transitions = watch.process_incremental(finalize_all=True)
        tag = "ALERT(%d)" % len(transitions) if transitions else "OK"
        print("%s  %-9s  n_req=%3d  state=%s"
              % (os.path.basename(p)[:8], tag,
                 watch.state["machine"]["n_requests"], watch.state["machine"]["state"]))
        for t in transitions:
            print("    - %s -> %s at %s: %s" % (t["from"], t["to"], fmt_utc(t["ts"]),
                                                "; ".join(t["evidence"] or [])))


# ---------------------------------------------------------------------------
# installer support: non-destructive settings.json hook merge
# ---------------------------------------------------------------------------

HOOK_MARKER = "claude-routing-watch hook"


def _hook_entry_is_ours(entry):
    if isinstance(entry, dict):
        for h in entry.get("hooks") or []:
            if isinstance(h, dict) and HOOK_MARKER in str(h.get("command") or ""):
                return True
    return False


def merge_hooks_into_settings(settings_path, wrapper_command=None, dry_run=False):
    """Idempotently merge observational PostToolUse + Stop hook entries into
    ~/.claude/settings.json. Backs up first; preserves every existing hook.
    Returns (settings, changed). Never touches anything in dry-run mode."""
    settings_path = os.path.expanduser(settings_path)
    wrapper = wrapper_command or os.path.join(HOME, ".local", "bin", "claude-routing-watch")
    settings = {}
    if os.path.exists(settings_path):
        with open(settings_path, encoding="utf-8") as fh:
            settings = json.load(fh)
    if not isinstance(settings, dict):
        raise ValueError("%s is not a JSON object" % settings_path)
    before = json.dumps(settings, sort_keys=True)
    backup = settings_path + ".bak-claude-routing-watch"
    hooks = settings.setdefault("hooks", {})
    wanted = {
        "PostToolUse": {"matcher": "*", "hooks": [
            {"type": "command", "command": "%s hook post-tool" % wrapper}]},
        "Stop": {"hooks": [
            {"type": "command", "command": "%s hook stop" % wrapper}]},
    }
    for event, entry in wanted.items():
        lst = hooks.setdefault(event, [])
        if not isinstance(lst, list):
            continue
        lst[:] = [e for e in lst if not _hook_entry_is_ours(e)]
        lst.append(entry)
    changed = json.dumps(settings, sort_keys=True) != before
    if dry_run or not changed:
        return settings, changed
    if os.path.exists(settings_path):
        with open(settings_path, encoding="utf-8") as fh:
            backup_content = fh.read()
        with open(backup + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(backup_content)
        os.replace(backup + ".tmp", backup)
    tmp = settings_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, settings_path)
    return settings, changed


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_argparser():
    p = argparse.ArgumentParser(
        prog="claude-routing-watch",
        description="Bidirectional Claude Code routing watchdog (purely observational).")
    p.add_argument("mode", nargs="?", default=None,
                   choices=["watch", "scan", "hook", "replay", "audit",
                            "test-notify", "check"],
                   help="mode shortcut (same as the flags below)")
    p.add_argument("--watch", action="store_true", help="long-running watcher loop")
    p.add_argument("--scan", action="store_true", help="single incremental pass")
    p.add_argument("--hook", metavar="MODE", help="hook mode: post-tool|stop")
    p.add_argument("--interval", type=float, default=None,
                   help="watch loop seconds (default 5)")
    p.add_argument("--replay", metavar="JSONL", help="replay a transcript from byte 0")
    p.add_argument("--dry-run-notify", action="store_true",
                   help="print Telegram messages instead of sending")
    p.add_argument("--audit", action="store_true", help="historical audit")
    p.add_argument("--recent", type=float, default=48.0,
                   help="audit window hours (default 48)")
    p.add_argument("--host", default=None, help="host name for notifications/reports")
    p.add_argument("--projects-dir", default=None, help="override projects dir")
    p.add_argument("--json", default=None, help="audit JSON output path")
    p.add_argument("--markdown", default=None, help="audit markdown output path")
    p.add_argument("--test-notify", action="store_true", help="send a test notification")
    p.add_argument("--channel", default=None, help="telegram channel override")
    p.add_argument("--dry-run", action="store_true", help="test-notify dry run")
    p.add_argument("--config", default=None, help="config file path")
    p.add_argument("--check", nargs="+", metavar="JSONL", help="upstream --check mode")
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # subcommand normalization: `claude-routing-watch watch` == `--watch`
    if argv and argv[0] in ("watch", "scan", "audit", "test-notify", "replay", "hook"):
        mode = argv.pop(0)
        if mode == "replay":
            argv = ["--replay"] + argv
        elif mode == "hook":
            argv = ["--hook"] + argv
        else:
            argv = ["--" + mode] + argv
    # upstream compatibility: `--recent [hours]` behaves as `audit --recent N`
    if argv and argv[0] == "--recent":
        rest = argv[1:]
        hours = rest[0] if rest and not rest[0].startswith("-") else "48"
        rest = rest[1:] if rest and not rest[0].startswith("-") else rest
        argv = ["--audit", "--recent", hours] + rest
    args = build_argparser().parse_args(argv)
    config = load_config(args.config)
    if args.host:
        config["host"] = args.host
    if args.interval:
        config["watch_interval_s"] = args.interval

    if args.watch:
        return run_watch(config, interval=args.interval)
    if args.scan:
        transitions, messages = run_scan(config, dry_run=False,
                                         projects_dir=args.projects_dir)
        for msg in messages:
            print(msg)
        print("scan: %d transitions" % len(transitions))
        return 0
    if args.hook:
        if args.hook not in ("post-tool", "stop"):
            sys.stderr.write("hook mode must be post-tool or stop\n")
            return 2
        return run_hook(args.hook, config)
    if args.replay:
        run_replay(args.replay, config, dry_run_notify=args.dry_run_notify)
        return 0
    if args.audit:
        run_audit(config, hours=args.recent, host=args.host,
                  projects_dir=args.projects_dir,
                  json_path=args.json, md_path=args.markdown)
        return 0
    if args.test_notify:
        run_test_notify(config, channel=args.channel, dry_run=args.dry_run)
        return 0
    if args.check:
        run_check(args.check, config)
        return 0
    build_argparser().print_help()
    return 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.exit(main() or 0)
