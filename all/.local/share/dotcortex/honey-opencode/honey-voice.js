import { spawn } from "node:child_process";
import { readFileSync } from "node:fs";

const HOOK = `${process.env.HOME}/.local/bin/honey-claude-voice-reply`;
const STATE = `${process.env.HOME}/.config/opencode-telegram-bot`;
const BIN = "/usr/local/share/dotcortex/DotCortex/all/.local/bin";

export const HoneyVoice = async ({ client }) => {
  const spoken = new Set();
  return {
    event: async ({ event }) => {
      if (event.type !== "session.idle") return;
      try {
        const id = event.properties.sessionID;
        const session = (await client.session.get({ path: { id } })).data;
        if (!session || session.parentID) return;
        const list = (await client.session.messages({ path: { id } })).data || [];
        const last = list[list.length - 1];
        if (!last || last.info.role !== "assistant" || spoken.has(last.info.id)) return;
        const text = last.parts.filter((p) => p.type === "text" && !p.synthetic).map((p) => p.text).join("\n").trim();
        if (!text) return;
        spoken.add(last.info.id);
        const chat = /^TELEGRAM_ALLOWED_USER_ID=["']?(\d+)/m.exec(readFileSync(`${STATE}/.env`, "utf8"))?.[1];
        if (!chat) return;
        const env = { ...process.env, HONEY_VOICE_SEAT: "possum", TELEGRAM_STATE_DIR: STATE, PATH: `${process.env.PATH}:${BIN}` };
        const child = spawn(HOOK, [], { stdio: ["pipe", "ignore", "ignore"], env });
        child.on("error", () => {});
        child.stdin.end(JSON.stringify({ tool_input: { chat_id: chat, text } }));
      } catch {
        // A voice problem must never disturb the session.
      }
    },
  };
};
