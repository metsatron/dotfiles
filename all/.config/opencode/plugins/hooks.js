// OpenCode hooks plugin — v2 shape (default export with id + effect).
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { Plugin } from "@opencode/plugin/effect";
import { Effect, Stream } from "effect";

const execute = promisify(execFile);

export default Plugin.define({
  id: "dotcortex-opencode-hooks",
  effect: (ctx) =>
    Effect.gen(function* () {
      yield* Effect.forkScoped(
        ctx.event
          .subscribe({ types: ["session.idle"] })
          .pipe(
            Stream.runForEach(() =>
              Effect.promise(async () => {
                try {
                  await execute("claude-hook-stop", [], { timeout: 30000, maxBuffer: 65536 });
                } catch {
                  // Fail-closed: a stop-hook refusal must never destabilize the event loop.
                }
              }),
            ),
            Effect.catchCause(() => Effect.void),
          ),
      );
    }),
});
