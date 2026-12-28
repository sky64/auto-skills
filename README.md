# auto-skills

Gives each git repo only the skills its stack needs. It works with Claude Code,
Codex, pi, and any agent that reads `.agents/skills/`.

At every session start in a git repo, it detects the stack (config files,
extensions, and npm, Python and Cargo dependencies). It then links the matching
skills from a large skill library into the repo:

- `.agents/skills/` for Codex, pi, Cursor, Gemini CLI and others;
- `.claude/skills/` for Claude Code;
- plus Claude-only subagents and path-scoped rules.

With the Claude Code plugin it also links a repo's worktrees right after a
session creates one (`git worktree add`, `orca worktree create`), so a worker
agent started in a fresh worktree has its skills. `install-hook` alone adds
only the session-start scan.

When the stack changes it cleans up, removing only what it added. Nothing is
committed: everything is hidden through the repo's own `.git/info/exclude`.

## Why

We wanted [ECC](https://github.com/affaan-m/ECC)'s 400+ skills, but the ECC
plugin loads every skill and agent description into every session in every
project: about 48k tokens before you type anything. auto-skills keeps the
library on disk, unloaded, and gives each repo only its slice:

- a Go service: about 300 tokens
- a 6-stack app: about 1,600 tokens
- a 12-stack monorepo: about 2,800 tokens

## Install

**1. A skill library**, pick one:

```bash
claude plugin marketplace add affaan-m/ECC        # Claude Code users (marketplace only; don't install the ECC plugin)
git clone --depth 1 https://github.com/affaan-m/ECC ~/.agents/auto-skills/library/ecc   # any agent
```

**2. The skill**, any one of:

- **Orca skill share:** install from the share link. Orca puts it in
  `~/.agents/skills/auto-skills` and links it into each agent's folder.
- **Claude Code plugin:**
  `claude plugin marketplace add sky64/auto-skills` then
  `claude plugin install auto-skills@auto-skills`. This includes the Claude
  hook, so skip step 3 for Claude.
- **By hand:** copy `skills/auto-skills/` to `~/.agents/skills/auto-skills/`.

**3. The session-start scan**, for every agent you use:

```bash
python3 -I ~/.agents/skills/auto-skills/scripts/auto_skills.py install-hook   # or --agent claude|codex|pi|all
```

Codex asks you to approve the new hook on its next start, and needs
`hooks = true` under `[features]` in `~/.codex/config.toml`.

Or ask your agent "set up auto-skills"; the skill tells it how.

Requires `git` 2.5+ and Python 3.8+ as `python3`, on Linux or macOS. Python 3.11+
adds `pyproject.toml`, `Pipfile` and `Cargo.toml` dependency signals.

## Use

Nothing to do: open a repo in your agent. New skills appear from the next
session; in the first one the agent is told where they are. The skill's
[SKILL.md](skills/auto-skills/SKILL.md) covers the commands, opting out,
customising the stack map, and a one-line Orca setup script so new worktrees
have their skills from the first session.

## Layout

```
skills/auto-skills/          the skill (Agent Skills format)
  SKILL.md                   start here
  scripts/auto_skills.py     scanner + hook installer (stdlib Python, no dependencies)
  scripts/map.json           stack -> skills mapping
  references/                safety model, map format, troubleshooting
  assets/pi-extension.ts     installed for pi by install-hook
  agents/openai.yaml         Codex UI metadata
hooks/hooks.json             Claude Code plugin hooks (session start, after a worktree command)
.claude-plugin/              Claude Code plugin + marketplace manifests
tests/                       49 adversarial tests: python3 -I -B -m unittest discover -s tests
```

## Safety

The hook runs in every repo you open, so it treats repo contents as untrusted:

- ownership records live outside the repo;
- it never writes through symlinks, and only deletes what it recorded;
- it writes git exclusions before creating anything;
- it always fails open.

See [references/safety-model.md](skills/auto-skills/references/safety-model.md).

License: MIT.
