---
name: auto-skills
description: >-
  Gives each git repo only the skills its stack needs, for Claude Code, Codex, pi
  and any agent that reads .agents/skills. At session start it detects the repo's
  stack (languages, frameworks, databases, tools) and links matching skills from
  a large skill library (ECC by default) into the repo, instead of loading the
  whole library into every session (~48k tokens for ECC). Use when the user wants
  to set up, install, remove or troubleshoot auto-skills, asks which skills a
  repo got and why, wants to rescan, preview across many repos, change the stack
  mapping, opt a repo out, or add a missing skill library.
license: MIT
compatibility: >-
  Requires git (2.5+) and python3 (3.8+; 3.11+ for pyproject/Cargo dependency
  signals) on Linux or macOS. Session-start hooks for Claude Code, Codex and pi;
  other agents use the links once any of those has run.
metadata:
  version: "0.7.1"
  author: sky64
  tags: "skills, setup, session-start, hooks, token-budget, ecc, per-project, claude-code, codex, pi"
---

# auto-skills

Gives each git repo only the skills its stack needs. It works across agents.

## For humans: quick start

1. **Get a skill library.** Pick one:
   - Claude Code users: `claude plugin marketplace add affaan-m/ECC`. This adds
     the marketplace only; don't install the ECC plugin.
   - Anyone: `git clone --depth 1 https://github.com/affaan-m/ECC ~/.agents/auto-skills/library/ecc`
2. **Turn on the session-start scan** for every agent you use. `SKILL_DIR` is
   this folder; Orca installs shared skills under `~/.agents/skills/`.
   ```bash
   python3 -I "$SKILL_DIR/scripts/auto_skills.py" install-hook                 # every agent found
   python3 -I "$SKILL_DIR/scripts/auto_skills.py" install-hook --agent codex   # or just one
   ```
   **Codex:** approve the new hook when Codex asks on its next start. It also
   needs `hooks = true` under `[features]` in `~/.codex/config.toml`; the
   command tells you if that's missing.
3. **Preview** what it would do across your projects (changes nothing):
   ```bash
   python3 -I "$SKILL_DIR/scripts/auto_skills.py" scan-all ~/projects
   ```

That's it. Open any repo in your agent and it gets the matching skills.
Remove the scan with `uninstall-hook` (same `--agent` options).

Or just ask your agent "set up auto-skills"; the steps below tell it how.

## Why this exists

We wanted the skills from [ECC](https://github.com/affaan-m/ECC), a library of
400+ skills, 71 agents and per-language rules. Installed the usual way, it
loads every skill description into **every session in every project**: about
**48k tokens** before you type anything, mostly for stacks the repo doesn't
use. We didn't want to pay that. auto-skills keeps the library on disk,
unloaded, and gives each repo its slice:

| Repo | Stacks | Always-on cost |
|---|---|---|
| Go service | 1 | ~300 tokens |
| TS/React/Vite + Python/FastAPI app | 6 | ~1,600 tokens |
| Large polyglot monorepo | 12 | ~2,800 tokens |
| Whole ECC plugin, any repo | all | ~48,000 tokens |

## What it puts in a repo

| What | Where | Read by |
|---|---|---|
| Skills | `.agents/skills/<name>` (symlink) | Codex, pi, Cursor, Gemini CLI and other Agent Skills readers |
| Skills | `.claude/skills/<name>` (symlink) | Claude Code |
| Subagents | `.claude/agents/<name>.md` (symlink) | Claude Code only |
| Path-scoped rules | `.claude/rules/ecc-<lang>/*.md` (**copied**) | Claude Code only; load only when matching files are touched |

All of it is hidden from git through the repo's own `.git/info/exclude`; it
never edits `.gitignore` and never commits. Its record of what it added lives
outside the repo, in `~/.agents/auto-skills/state/`. It only ever removes what
it recorded, never your files.

The Claude Code plugin also runs after a shell command that contains `worktree`
followed by a space (`git worktree add`, `orca worktree create`) and links every
worktree that belongs to the session's repo. It runs once that command has
finished, so start another agent in a new worktree with a later command, not
inside the one that creates it.

New links register from an agent's **next** session, because agents load skills
at startup. In the session that creates them, the startup message lists the
`SKILL.md` paths so the agent can read them directly.

## For agents: workflow

`SKILL_DIR` is the directory containing this file. Run the script as
`python3 -I "$SKILL_DIR/scripts/auto_skills.py" <command>`.

**"Set up auto-skills":**
1. Check for a library: run `status` in any repo with code. If it reports
   "skill library not found", give the user the two options in quick start
   step 1 and let them choose; cloning is a network action.
2. Run `install-hook`, with `--agent` if the user named their agents, and relay
   its output. For Codex, tell the user to approve the hook on Codex's next
   start, and to enable hooks if the output says they're off.
3. Offer a `scan-all <their projects folder>` preview.

**"Which skills did this repo get / why?":** run `status <repo>`. It's a dry
run that lists the stacks, plus what would be added, removed or skipped and why.

**"Rescan now":** `apply <repo>`.

**"Change what a stack gets" or "add a stack":** follow
[references/map-format.md](references/map-format.md). Never edit the bundled
`scripts/map.json`; copy it to `~/.agents/auto-skills/map.json` first.

**"Turn it off here":** `mkdir -p .claude && touch .claude/auto-skills.off`.
Existing links stay; they're listed in the repo's record under
`~/.agents/auto-skills/state/` if the user wants them removed.

**"Is it safe?":** summarise [references/safety-model.md](references/safety-model.md).

**Something looks wrong:** check
[references/troubleshooting.md](references/troubleshooting.md).

## Commands

| Command | Does |
|---|---|
| `status [repo]` | Dry run for one repo |
| `apply [repo]` | Apply now |
| `scan-all <dir> [--apply]` | Each git repo directly inside `<dir>` (one level); dry run unless `--apply` |
| `map` | Print which `map.json` is in use |
| `install-hook [--agent claude\|codex\|pi\|all]` | Add the session-start scan (default: every agent found) |
| `uninstall-hook [--agent ...]` | Remove it again |
| `hook [--agent codex\|pi]` | What the installed hooks run; reads the agent's hook JSON on stdin |
| `hook-worktrees` | What the plugin runs after a worktree command; links every worktree of the session's repo |

**Environment variables:**
- `AUTO_SKILLS_HOME`: auto-skills' own folder (map, state). Default `~/.agents/auto-skills`.
- `AUTO_SKILLS_MAP`: use this map file.
- `AUTO_SKILLS=off`: skip for one session.
- `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR`: honoured as each agent does.

## Orca tip

Orca's per-repo **setup script** runs whenever it creates a new worktree, and a
fresh worktree has none of these links. Worktrees a Claude Code session creates
are covered by the plugin's worktree hook (above). For worktrees made in Orca's own UI and
opened with another agent, add this line to the setup script so the agent has
its skills from the first session:

```bash
S=$(ls "$HOME"/.agents/skills/auto-skills/scripts/auto_skills.py "$HOME"/.claude/plugins/cache/*/auto-skills/*/skills/auto-skills/scripts/auto_skills.py 2>/dev/null | sort -V | tail -1); [ -n "$S" ] && python3 -I "$S" apply . || true
```

## Limits

- **Session-start hooks** are built for Claude Code, Codex and pi. Other agents
  read the `.agents/skills` links once one of those, or the Orca setup line
  above, has run in the repo.
- **The worktree hook** comes with the Claude Code plugin only (`install-hook`
  adds the session-start scan, not this). It covers the repo the session was
  started in, not a worktree created for some other repo, and needs git 2.36+.
- **Rules and subagents** are Claude Code formats, so only Claude gets them.
  Other agents get the skills.
- **Linux and macOS.** On Windows, symlinks need extra privileges.

## More

- [references/safety-model.md](references/safety-model.md): how it protects
  your repos and settings (it runs automatically in any repo you open).
- [references/map-format.md](references/map-format.md): how stacks are
  detected and mapped, and how to customise them.
- [references/troubleshooting.md](references/troubleshooting.md): common
  messages and fixes.
