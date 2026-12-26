# Cortex Launch from a signed-in Caddy page

This is a design page only. It describes how a signed-in Caddy page could ask for one catalogue action to run on one named machine. No web service, Caddy route, browser handler or keybinding is implemented here.

## Request: id and target, nothing else

A signed-in Caddy page would submit one run request to a future Caddy-owned server-side handler. The request body contains exactly two fields and nothing else: `{"id": "<catalogue action id>", "target": "<machine key from the tracked machine registry>"}`.

No command, executable, argument list, shell string, working directory, environment variable, adapter choice, confirmation flag, output path or free-text parameter may appear in the request. The handler looks up `id` in the validated Cortex Launch catalogue, looks up `target` in the machine registry, then invokes the fixed local program as `cortex-launch run <id> <target>`. For a remote target that program calls `cortex-launch run <id>` on the target over the existing fleet SSH transport and sends only the action id.

The answer must distinguish at least: refused because the catalogue is stale, the id is unknown, the target is unknown or wrong for the action's role, or no desktop session exists; started; and a receipt reference. A receipt contains only id, machine, start, end and exit code, never action output. A page request is not a claim that a window appeared on the target display; proving the display location independently of a hub receipt remains separate acceptance work.

## What protects it

- **Authenticated operator only.** The existing Caddy sign-in session identifies the operator account. A plain web page, an unauthenticated tailnet peer, a browser extension content script, a copied link or a desktop selection grants no authority by itself. The server-side handler must check the authenticated principal, action grant and target authorization on every request, at execution time, with default deny.
- **Origin, CSRF and replay controls.** Exact same-origin checks, a CSRF token or equivalent for the signed-in session, a request id/nonce, expiry and anti-replay binding to principal, action and target. Retries must deduplicate rather than launch twice.
- **Strict body and identifier checks.** Reject unknown fields, wrong types, oversized values and anything other than the two allowed fields. The action id must match the catalogue id syntax and resolve to one catalogue row; the target must resolve to one registered machine key. There is never a shell string, arbitrary argv, environment injection or credential in the request.
- **Revalidate at every boundary.** The handler validates the catalogue revision and schema on each request; `cortex-launch run` validates it again locally; the target-side runner re-reads and validates it before running. Roles from the machine registry, the fixed argv, working directory, effect, confirmation rule and time limit are enforced at each step. A failed or refused request never falls back to another machine or to a local run.
- **Confirmation stays explicit.** An entry marked as asking first, such as the no-argument Telegram export pipeline, must not be auto-confirmed by a web request. The runner asks in the visible terminal before starting; a Caddy-page confirmation, if added later, would be additional, not a substitute.
- **Narrow execution surface.** The handler never exposes a generic shell, action output, environment, credentials, clipboard or user paths. It calls only the fixed Cortex Launch program with the typed id and target; the remote transport uses the tracked fleet SSH options (batch public-key only, no password or keyboard-interactive auth, bounded attempts) and never sends a command. Audit records and responses redact secrets and do not include action output; receipts stay minimal.
- **Separate request identity from the terminal.** The web request's session cookie or bearer path is never reused as a job credential, never relayed to a terminal or target, and never placed in a menu row.

## What must be decided

1. Which authenticated account or group may submit requests, and the default-deny grant table of which actions and which targets each may request.
2. Where the server-side handler lives and how it reaches `cortex-launch` locally: inside an existing Caddy-owned service, a narrow loopback/Unix-socket broker, or another unchanged service; under which OS account; and how peer identity is checked. No web service is part of this job.
3. The confirmation user experience, particularly for a remote target where the prompt appears in the target's visible terminal rather than the browser, and whether the page adds a second confirmation step.
4. The HTTP/JSON response contract, request-id and expiry semantics, idempotency window, receipt retention and readback, and how the page learns an exit code without receiving action output.
5. Target selection and adapter policy: how a headless target is marked or configured for the named tmux adapter when the request body cannot carry an adapter flag, and which targets are offered desktop terminals.
6. Audit and privacy details: what is logged, for how long, how output and secrets stay out, and how the operator reviews past runs.
7. Concurrency and locking for actions that touch shared state, rate limits for requests, and how revoked sessions or revoked machine access stop future runs.
8. Whether any browser-side capability layer is needed in addition to the authenticated server-side handler, or whether the handler alone is the authority boundary for the later menu and Lighthouse design.
9. Which free launcher key, if any, should open `rofi-cortex`; this slice names a candidate but binds nothing.
