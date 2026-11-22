# Hermes voice adapter repair (2026-11-23)

## What was wrong

`~/.hermes/agent-hooks/hermes_voice.py` was a 48-line `runpy` shim that loaded
`__pycache__/hermes_voice.cpython-313.pyc`. Nothing in the repository owned it:

- no `hermes_voice.py` or `hermes-voice-guard` source block existed in any root
  `*.org` file (searched the whole DotCortex checkout);
- the shim itself said the readable source was lost to a self-referential
  symlink and the bytecode was the survivor;
- `hermes-voice-guard` was likewise an unowned deployed artifact.

Consequences observed in production:

1. `agent/shell_hooks.py` `run_once` under the native CPython 3.14 bootstrap
   returns 1 with `hermes_voice: compiled module is cpython-313 but this is 3.14`.
   Live dispatch currently works (the approval/reload restored real hook
   dispatch and the live voice log shows actual `ROUTED` lines), so the 3.14
   failure is a reproduced interpreter-boundary defect, not proof that every
   live reply fails today.
2. A real `NO_REPLY` reply (8 characters) was invoked and routed at 05:43 on
   2026-11-23 because the bytecode hook had no `NO_REPLY` guard.

## What replaces it

Source-owned, stdlib-only files, tangled from `agents-hermes.org`:

| Path | Purpose |
| --- | --- |
| `all/.hermes/agent-hooks/hermes_voice.py` | portable adapter (runs on 3.13 and 3.14) |
| `all/.local/bin/hermes-voice-guard` | mute expiry + exec of the adapter |
| `all/.local/share/dotcortex/tests/test-hermes-voice-adapter.py` | TDD suite, stub relay only |

Behavior preserved or tightened:

- exact payload extraction from `extra.platform` / `extra.assistant_response`
  and top-level `session_id`;
- `HERMES_HOME` first, `HERMES_DIR` only as legacy fallback;
- `hermes-voice.off` is a hard skip; only an **owned** mute — zero-byte regular
  file, same effective uid, `lstat` not a symlink, strictly older than 6h — is
  renamed `.expired-<mtime>` and logged. A symlink (including a dangling one), a
  non-empty file or a foreign-owned file stays honoured and is never renamed; an
  existing archive target is never overwritten;
- `hermes-voice.speaker` is **required** and selects `lane=speaker`; when it is
  absent the call is refused as unsupported (there is no default lane);
- exact `NO_REPLY`, empty, malformed and non-Telegram turns skip with an
  explicit log reason;
- canonical relay only: `claude-hook-voice-reply` with
  `CLAUDE_WARM_HERDR_AGENT=hermes` and `{"tool_input":{"text":...}}` on stdin;
- the worker is detached (`start_new_session`, `close_fds`, stdio to
  `DEVNULL`) and fed from a spool file, so the hook returns in milliseconds;
- no SQLite read: the speaker lane no longer needs `state.db`;
- no direct `pvox say`, `aplay` or SSH playback.

## Mode support statement

The old hook also produced a Telegram **voice bubble** by calling the Bot API
with a chat id from `state.db`. No documented native CLI exposes that lane, and
guessing one is not permitted. The adapter therefore has exactly one audio lane:
`hermes-voice.speaker` (Lane B, the canonical relay). There is **no audible
fallback**. When the speaker sentinel is absent the hook exits nonzero, prints
`telegram-bubble-unsupported` on stderr and logs
`REFUSE telegram-bubble-unsupported`; nothing is handed to the relay, so
unsolicited speaker audio is never substituted for the bubble the old hook
would have produced. The live `hermes-voice.speaker` file is not modified by
this work, so the current speaker lane keeps behaving exactly as it does now.

## Install / recovery scope (for the parent, not performed here)

Existing live acceptance stands: the operator hears voice today, so the running
gateway dispatch is healthy; the 3.14 failure is a reproduced interpreter-boundary
defect, not a claim that every live reply is broken.

1. Back up the shell-hook allowlist before any state change.
2. Install the three tangled outputs into the seat's live paths:
   `~/.hermes/agent-hooks/hermes_voice.py`,
   `~/.local/bin/hermes-voice-guard`,
   `~/.local/share/dotcortex/tests/test-hermes-voice-adapter.py`.
3. Approve exactly the configured guard command with the supported native writer
   (`agent/shell_hooks.py::_record_approval`) — the allowlist entry must match
   the full `post_llm_call` command string byte for byte. Do **not** enable
   `hooks_auto_accept`; the narrow approval is the whole point.
4. Reload with `reload_gateway_plugins` (no gateway restart, PID must stay the
   same). Confirm the configured `post_llm_call` hook is registered, both hook
   adapters are present, and the five enabled custom plugins are still enabled.
5. Run `python3 <adapter> --self-check` with the gateway interpreter, then one
   production `shell_hooks.run_once` probe and one audible queue probe outside
   the test suite. A relay `RELAY-SUBMITTED` line (formerly `ROUTED`) proves only
   that the detached spawn was handed the payload; it is not accepted playback.
   Only the player's own receipt establishes that a reply was heard.
6. Recovery: restore the backed-up `~/.hermes/agent-hooks/hermes_voice.py` **and**
   `~/.local/bin/hermes-voice-guard` first (not only the allowlist), then the
   previous guard command and its allowlist entry; do not move `state.db` (it
   stays on NFS) and do not restart the gateway. All three files are tangled
   from `agents-hermes.org` (`hermes-voice-adapter`, `hermes-voice-guard`,
   `hermes-voice-adapter-tests`): a scoped `org-babel-tangle` of that one file
   regenerates them byte for byte and leaves the file's two pre-existing
   outputs (`linux/.local/bin/hermes-usage-state`,
   `linux/.local/bin/hermes-route-candidates`) unchanged — that reproducibility,
   not a hand edit, is the proof the deployed artifacts are the source.

No separate `hermes-voice-check` installer was added in this pass; the test
suite plus `--self-check` cover the read-only health questions, and adding a
fourth artifact was outside the remaining time budget.
