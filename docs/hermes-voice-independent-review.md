# Independent acceptance review — Hermes pVox adapter

**Verdict: PASS** (source-only, not deployed)

- Reviewed revision: `f7b99f542fedfcfd4dc0796d1a95596ba22f408e`
- Branch: `hermes/voice-continuity-20261123`
- Parent / base: `2008d8d331173f2052f4d312495c1a2ab6af778b` (matches)
- Reviewer: independent Hermes subagent, deepseek-v4.1-flash-flex, 2026-11-23
- Scope: exactly the five committed paths. No code, test, metadata, install,
  restart, SSH or live-relay action was taken.

## Committed blobs verified (git show HEAD:<path> and worktree identical)

| Path | sha256 |
| --- | --- |
| `agents-hermes.org` | `d0f90cc58d9d32d141fa60fbf7915c9af0b94079001964f20f99c34acc553aa2` |
| `all/.hermes/agent-hooks/hermes_voice.py` | `3c23a4533f5b72a4e52a58e73ab4ad5ab09030a63fdd06a54cc7d243a48e8bb4` |
| `all/.local/bin/hermes-voice-guard` | `75fcc2b7f1282bff42ddf0dd00ba90ff5f96973a2c130de652e7d924c425b719` |
| `all/.local/share/dotcortex/tests/test-hermes-voice-adapter.py` | `95927b73b3ebcf7349a0893cfd0f28390ec9f23d69a722be0ddee60fb4f837e6` |
| `docs/hermes-voice-repair.md` | `d3022274437ff22c3c7e0262a862a994fb3700332786edbbf38432957934d972` |

All five match the hashes supplied with the candidate. Worktree was clean except
a pre-existing foreign file `?? .mail-auryn-tmp-custody-179537370843.txt`, left
untouched.

## Frozen acceptance copy

`git archive` of the five paths at `HEAD`, extracted with the repo-root layout
required by `Path(__file__).parents[5]`, into:

`/home/metsatron/.local/state/hermes-voice-review/f7b99f542-20261123T064342-9837`

Frozen-file hashes were re-checked after extraction and matched the table above.

## Producer suite

`PYTHONDONTWRITEBYTECODE=1 python3.13 all/.local/share/dotcortex/tests/test-hermes-voice-adapter.py -v`

- CPython 3.13.5: **Ran 22 tests — OK** (no skips)
- CPython 3.14.7 (uv-managed; no `python3.14` on `PATH`): **Ran 22 tests — OK**
- `*.pyc` / `__pycache__` created: **0**; repository status unchanged after the run.

## Independent regression (authored in the freeze, not from the committed suite)

`independent-regression.py` (sha256
`1a1ac2a0de0b48bf0b89a057ba7d18dc12c338ad0d70382b50f49097c07abfea`) drives the
committed adapter as a subprocess with a stub relay and a temporary `HERMES_HOME`;
it never touches the live relay.

| Case | Assertion | 3.13 | 3.14 |
| --- | --- | --- | --- |
| A | exact native payload, `extra.assistant_response="NO_REPLY"` → rc 0, `{}` stdout, **no relay receipt**, `SKIP no-reply` logged | PASS | PASS |
| B | `.speaker` absent → rc 3, `telegram-bubble-unsupported` on stderr, no receipt, no `RELAY-SUBMITTED` | PASS | PASS |
| C | dangling `.off` symlink → rc 0, no receipt, symlink preserved, no `.expired-*`, `SKIP off` | PASS | PASS |
| D | speaker lane → exactly one receipt, `CLAUDE_WARM_HERDR_AGENT=hermes`, stdin exactly `{\"tool_input\":{\"text\":…}}`, `RELAY-SUBMITTED lane=speaker` | PASS | PASS |

18/18 checks pass on both interpreters. Disclosure: the first two harness runs
failed only because of harness defects (case B/C inherited a `NO_REPLY` default,
then case A inherited normal text); the harness was corrected, the adapter was
not. No run produced a contrary adapter behaviour.

## Code-level contract observations

- Payload read is exactly `extra.platform`, `extra.assistant_response` and
  top-level `session_id`; non-string values degrade to empty and skip.
- Mute handling uses `os.lstat`: symlink (including dangling), non-regular,
  foreign-owned, non-empty, and collision with an existing `.expired-*` target
  are honoured and never renamed. `os.path.lexists` gates the check.
- `RELAY-SUBMITTED` is logged only after `subprocess.Popen` succeeds and
  explicitly means "handed to the detached spawn", not playback.
- Detach path: spool file on stdin, `stdout/stderr=DEVNULL`,
  `start_new_session=True`, `close_fds=True`; producer test bounds the return at
  <2s against a 2.5s relay (budget 8s).
- Relays only through `claude-hook-voice-reply` with
  `CLAUDE_WARM_HERDR_AGENT=hermes`; no `pvox say`, `aplay`, SSH, SQLite or
  network/model API import exists in the adapter or guard (only a docstring
  reference to the retired `state.db` lane).
- `HERMES_HOME` (then legacy `HERMES_DIR`) drives every path, including the log;
  the real `~/.hermes` is not consulted when the profile override is set.

## Tangle round-trip

`emacs -Q --batch (require 'org) (org-babel-tangle-file "agents-hermes.org")` in
the freeze tangled 5 blocks. All five outputs were byte-identical to the
committed blobs: the three new artifacts above plus the two pre-existing
`linux/.local/bin/hermes-usage-state` (`9e86d75b…`) and
`linux/.local/bin/hermes-route-candidates` (`1a310788…`), and `agents-hermes.org`
itself was unchanged (`d0f90cc5…`).

## Limits

Source acceptance only. The live speaker lane was not exercised, the live relay
was not probed, the retired 3.13 bytecode shim was not executed, and nothing was
installed, reloaded or restarted. The 3.14 evidence uses the uv-managed 3.14.7
interpreter because no `python3.14` is on `PATH`.

This review file is the only worktree write; it is intentionally uncommitted so
`HEAD` remains exactly the reviewed revision.
