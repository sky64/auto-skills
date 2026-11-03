# auto-skills troubleshooting

| You see | Meaning | Fix |
|---|---|---|
| `skill library not found at …` | No library at any `source` path | `claude plugin marketplace add affaan-m/ECC`, or `git clone --depth 1 https://github.com/affaan-m/ECC ~/.agents/auto-skills/library/ecc` |
| `left alone: … is a symlink or not a directory` | `.claude/`, `.agents/` or a managed folder in this repo is a symlink | Intended protection. Replace the symlink with a real folder if you want auto-skills here. |
| `left alone: git would not ignore …` | A later `!` rule in `.git/info/exclude` un-ignores a path auto-skills would create | Remove that rule, or opt the repo out |
| `left alone: git could not list tracked files` | git failed (corrupt index, permissions) | Fix the repo; auto-skills changes nothing until git works |
| `… (tracked by git)` / `(something else is already there)` | That path is yours | Nothing to do; it's left alone on purpose |
| `… (edited or not ours; left alone)` | You changed a copied rule | Kept and no longer refreshed. Delete it to get the library version back. |
| Skills don't show in the session | Agents load skills at startup | Start a new session. Or, in Orca, add the setup-script line from SKILL.md. |
| Codex hook never runs | Hooks off, or hook not approved | `hooks = true` under `[features]` in `~/.codex/config.toml`, then approve the hook when Codex asks |
| pi hook never runs | Extension missing, or `python3` not on pi's PATH | `install-hook --agent pi`; check `~/.pi/agent/extensions/auto-skills.ts` exists |
| An `exit 0 # auto-skills:removed` hook in Codex | Placeholder left by uninstall so your other Codex hooks keep their approvals | Leave it, or delete it and re-approve the hooks after it |
| Two agents both scan | Expected | Runs are locked and idempotent; the second makes no changes |

Check what a repo would get: `python3 -I "$SKILL_DIR/scripts/auto_skills.py" status <repo>`.
