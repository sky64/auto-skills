# auto-skills map format


The map is the first of these that exists:

1. `$AUTO_SKILLS_MAP`
2. `$AUTO_SKILLS_HOME/map.json` (default `~/.agents/auto-skills/map.json`)
3. the bundled `scripts/map.json` in this skill

Never edit the bundled copy, because updates replace it. To customise, copy it to
`~/.agents/auto-skills/map.json` and edit that copy.

A stack fires when **any** of its `when` signals match:

- `glob`: a file name at any depth, or a path pattern when it contains `/`
- `ext`: file extensions, counted only when at least `ext_min` files match
- `npm`, `py`, `cargo`: dependency names from `package.json`, `pyproject.toml` /
  `requirements*.txt` / `Pipfile`, and `Cargo.toml`
- `text`: `{ "files": [...], "any": [...] }`, substrings to look for in named files

Each stack lists `skills`, `agents` and `rules` by their names in the library.
`baseline` applies to every repo where at least one stack matched. `ignore`
globs keep vendored, docs and template paths out of detection, so one stray file
doesn't trigger a stack.

After editing, run `status` on a repo to check the result.


## Top-level fields

| Field | Meaning |
|---|---|
| `source` | The skill library: a path, or a list of paths where the first that exists wins. `${CLAUDE_CONFIG_DIR}` and `${AUTO_SKILLS_HOME}` are expanded. The layout must be `skills/<name>/SKILL.md`, `agents/<name>.md`, `rules/<lang>/*.md`. |
| `shared_skills` | `true` (default): also link skills into `.agents/skills/` for non-Claude agents. |
| `ignore` | Globs kept out of detection (vendored code, docs, templates). |
| `ext_min` | Minimum number of files before an `ext` signal counts (default 3). Override per stack with `ext_min` on the stack. |
| `baseline` | `skills` / `agents` / `rules` added to every repo where at least one stack matched. |
| `stacks` | The list below. |

## A stack

```json
{ "id": "fastapi",
  "when": { "py": ["fastapi"] },
  "skills": ["fastapi-patterns", "api-design"],
  "agents": ["fastapi-reviewer"],
  "rules":  ["python"] }
```

Names are checked against the library; missing ones are skipped and reported by `status`.
