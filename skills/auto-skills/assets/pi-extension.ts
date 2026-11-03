// auto-skills:managed
// Installed by `auto_skills.py install-hook --agent pi`; remove with `uninstall-hook --agent pi`.
// On each pi session start it runs the auto-skills scanner for the session's repo, which links
// the skills that repo's stack needs into .agents/skills/ (pi reads that folder).
// @ts-nocheck
import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";

const SCRIPT = __AUTO_SKILLS_SCRIPT__;

export default function (pi) {
  pi.on("session_start", async (_event, ctx) => {
    if (!existsSync(SCRIPT)) return; // skill removed: do nothing
    try {
      const cwd = ctx?.cwd || process.cwd();
      const r = spawnSync("python3", ["-I", SCRIPT, "hook", "--agent", "pi"], {
        cwd,
        input: JSON.stringify({ cwd }),
        encoding: "utf8",
        timeout: 20000,
      });
      const out = (r.stdout || "").trim();
      if (!out) return;
      const msg = JSON.parse(out)?.hookSpecificOutput?.additionalContext;
      if (!msg) return;
      // Goes to the model with the next request (no extra turn), and is shown in the TUI.
      pi.sendMessage?.({ customType: "auto-skills", content: msg, display: true });
    } catch {
      // never break session start
    }
  });
}
