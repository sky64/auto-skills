# auto-skills safety model


The hook runs automatically in any repo you open, so it treats the repo's
contents as untrusted.

- **Ownership is recorded outside the repo** (`~/.agents/auto-skills/state/`). Nothing a repo contains can make
  the hook believe a file is its own.
- **It only removes what it recorded.** That means a symlink whose target is
  exactly the recorded one, or a rule copy whose bytes still match the recorded
  hash. A rule file you edited is kept and not refreshed. A symlink you made is
  never touched, even one pointing into the library.
- **It never writes through a symlink.** Every write and delete goes through
  directory handles opened without following symlinks, so swapping a folder for
  a symlink mid-run can't redirect anything. If `.claude/`, `.git/info/exclude`
  or a managed directory is a symlink, it leaves the repo alone.
- **It re-checks before every change.** A link is removed only if its target is
  still the recorded one. A rule copy is refreshed or removed only if its bytes
  still match, checked again just before the swap. New files never replace one
  that appeared meanwhile. An edit made mid-run wins, except in the sub-millisecond
  window between that last check and the swap.
- **It never touches paths git tracks,** whether it is creating, refreshing or
  cleaning up. If git can't say what is tracked, it changes nothing.
- **It never truncates.** An oversized exclude file, rule or settings file is
  refused, never rewritten from a partial read.
- **Nothing is committed.** Exclusions go into the repo's own
  `.git/info/exclude` *before* anything is created, and `git check-ignore`
  confirms each new path is actually ignored. A later `!` rule that would
  un-ignore one aborts the run. Worktrees share that file, so it's locked while
  being edited (an editor saving that file at the same instant could still lose
  its change). `.gitignore` is never touched.
- **It survives interruption.** It records what it's about to create before
  creating it, so a run killed halfway still recognises its own files next
  time.
- **It never breaks session start.** Errors are swallowed under a 15-second
  budget, reads are size-capped and never block on special files, and malformed
  manifests are skipped one by one.
- **Settings edits are careful.** `install-hook` and `uninstall-hook` lock, back
  up the exact original bytes, refuse invalid or oversized JSON, abort if the
  file changed meanwhile, and write atomically. Uninstall removes only its own
  hook entry. One limit remains: Claude Code doesn't offer a lock other
  programs can share. If it writes `settings.json` in the few milliseconds
  between the final check and the write, that change can be lost. Run these
  two commands when no session is changing settings; the backup lets you
  recover.

The source repo's `tests/test_auto_skills.py` (40 tests) exercises each of these against
hostile repos.


## Per-agent hook installs

- **Claude Code** (`~/.claude/settings.json`) and **Codex** (`~/.codex/hooks.json`) get one
  SessionStart entry, marked `# auto-skills:managed`. Install and uninstall touch
  only that entry, after an exact-byte backup next to the file.
- **Codex** additionally requires you to approve the hook. auto-skills never marks
  its own hook as trusted. Codex records each approval by the hook's position, so
  install only ever appends (or reuses its old slot), and uninstall never moves
  another hook. If hooks come after it, uninstall leaves an inert `exit 0`
  placeholder in its slot. Codex may list that for review; approving it is
  harmless.
- **pi** gets one file, `~/.pi/agent/extensions/auto-skills.ts`, marked
  `// auto-skills:managed`. An existing file without that marker is never
  overwritten or removed.
- Every hook command checks the script still exists and always exits 0, so a
  removed skill can't break an agent's startup.
