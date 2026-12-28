#!/usr/bin/env python3
"""auto-skills: set up the skills/agents/rules a repo's stack needs in its .claude/.

Runs as a Claude Code SessionStart hook (`auto_skills.py hook`), so every repo is
scanned when a session starts in it and re-scanned on every later session.

Safety model (the hook runs automatically in any repo you open, so the repo's
contents are untrusted):
  * Ownership state lives OUTSIDE the repo, under $AUTO_SKILLS_HOME/state/ (~/.agents/auto-skills).
    Nothing a repo contains can claim a file is ours.
  * Deletes only what that state recorded: a symlink whose target is exactly the
    recorded one, or a rule copy whose bytes still hash to the recorded value.
  * Never writes through a symlink: .claude/ and every managed directory must be
    real directories inside the repo; symlinked or tracked destinations are skipped.
  * Git exclusions are written (and verified) before anything is created.
  * Every hook failure is swallowed, under an internal time budget.

Works for Claude Code, Codex and pi (and any agent that reads .agents/skills/).

Opt a repo out:  mkdir -p .claude && touch .claude/auto-skills.off   (or AUTO_SKILLS=off)

Usage:
  auto_skills.py hook                       # SessionStart; reads hook JSON on stdin
  auto_skills.py hook-worktrees             # Claude Code PostToolUse; links every worktree of the repo
  auto_skills.py apply  [path] [--dry-run]
  auto_skills.py status [path]              # dry run
  auto_skills.py scan-all <dir> [--apply]   # every git repo directly inside dir
  auto_skills.py map                        # which map.json is in use
  auto_skills.py install-hook   [--agent claude|codex|pi|all]   # default: every agent found
  auto_skills.py uninstall-hook [--agent claude|codex|pi|all]
  auto_skills.py hook [--agent codex|pi]    # what the installed hooks run
"""
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python < 3.11: Cargo/pyproject dependency signals are skipped
    tomllib = None
try:
    import fcntl
except ImportError:  # non-POSIX: run without locks
    fcntl = None

HERE = Path(__file__).resolve().parent
CONFIG_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")          # Claude Code
CODEX_DIR = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")                  # Codex
PI_DIR = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".pi" / "agent")     # pi
# auto-skills' own home (map override, ownership state): agent-neutral, next to ~/.agents/skills
DATA_DIR = Path(os.environ.get("AUTO_SKILLS_HOME") or Path.home() / ".agents" / "auto-skills")
STATE_DIR = DATA_DIR / "state"
# Before 0.6, map and state lived under the Claude config dir. Read there as a fallback
# (that location is the user's own, so its records stay trusted); new writes go to DATA_DIR.
LEGACY_DIR = None if os.environ.get("AUTO_SKILLS_HOME") else CONFIG_DIR / "auto-skills"
# First match wins: $AUTO_SKILLS_MAP, your own map, the default shipped with the skill.
MAP_CANDIDATES = [os.environ.get("AUTO_SKILLS_MAP"), DATA_DIR / "map.json",
                  LEGACY_DIR / "map.json" if LEGACY_DIR else None, HERE / "map.json"]
OFF_FILE = ".claude/auto-skills.off"
EXCLUDE_BEGIN = "# >>> auto-skills (managed; do not edit) >>>"
EXCLUDE_END = "# <<< auto-skills <<<"
HOOK_MARK = "# auto-skills:managed"
TOMB_MARK = "# auto-skills:removed"
TOMBSTONE = {"type": "command", "command": f"exit 0 {TOMB_MARK}", "timeout": 5}
MAX_FILES = 50_000
MAX_READ = 512 * 1024
MAX_MANIFESTS = 200
MAX_TEXT_FILES = 20
HOOK_BUDGET_S = 15  # the configured hook timeout is 20
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
RULE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.md$")
KINDS = ("skills", "shared", "agents", "rules")
LINK_KINDS = ("skills", "shared", "agents")  # shared = .agents/skills, read by Codex, pi, Cursor, Gemini, ...


class OverBudget(Exception):
    """Raised by a hook's alarm. Not an OSError, so the handlers around file and git calls let it through."""


class Unsafe(Exception):
    """The repo's layout makes it unsafe to touch; leave it alone."""


# ---------------------------------------------------------------- small helpers

def valid_name(n):
    return isinstance(n, str) and bool(NAME_RE.match(n)) and ".." not in n


def norm_py(name):
    return re.sub(r"[-_.]+", "-", name).lower()


RO_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def read_fd(fd, limit):
    """Whole regular file, or None if it is not one or is larger than `limit` (never truncated)."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        return None
    chunks, left = [], limit + 1
    while left > 0:
        b = os.read(fd, min(65536, left))
        if not b:
            break
        chunks.append(b)
        left -= len(b)
    data = b"".join(chunks)
    return None if len(data) > limit else data


def safe_read_bytes(path, limit=MAX_READ, dir_fd=None):
    """Read a regular file without following a final symlink or blocking on FIFOs."""
    try:
        fd = os.open(path, RO_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        return read_fd(fd, limit)
    except OSError:
        return None
    finally:
        os.close(fd)


def safe_read(path):
    b = safe_read_bytes(path)
    return b.decode("utf-8", "replace") if b is not None else ""


MAX_RULE = 4 * 1024 * 1024


def sha_file(path, dir_fd=None):
    b = safe_read_bytes(path, limit=MAX_RULE, dir_fd=dir_fd)
    return hashlib.sha256(b).hexdigest() if b is not None else None


def atomic_write(path, data, mode=None):
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)  # replaces a symlink itself, never writes through it
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Lock:
    def __init__(self, path):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "a")
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def load_map():
    for c in MAP_CANDIDATES:
        if c and Path(c).is_file():
            return json.loads(Path(c).read_text()), Path(c)
    raise FileNotFoundError("no map.json found")


def toml(text):
    if tomllib is None:
        return {}
    try:
        d = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def as_dict(x):
    return x if isinstance(x, dict) else {}


def as_list(x):
    return x if isinstance(x, list) else []


# ---------------------------------------------------------------- git

def git(root, *args, timeout=10):
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def git_bytes(root, *args):
    """git's output untouched: text mode would turn a carriage return in a path into a newline."""
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def git_path(root, *args):
    """The one path git prints, read as bytes minus git's own newline, so a name ending in a space or a
    line break comes back exactly and cannot be taken for its namesake."""
    out = git_bytes(root, *args)
    return os.fsdecode(out[:-1]) or None if out and out.endswith(b"\n") else None


def repo_root(path):
    out = git_path(path, "rev-parse", "--show-toplevel")
    return Path(out).resolve() if out else None


def list_files(root, *flags):
    """Stream `git ls-files -z`, stopping at MAX_FILES entries."""
    try:
        p = subprocess.Popen(["git", "-C", str(root), "ls-files", "-z", *flags],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return []
    files, buf = [], b""
    try:
        while len(files) < MAX_FILES:
            chunk = p.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            *done, buf = buf.split(b"\0")
            files.extend(f.decode("utf-8", "replace") for f in done if f)
    finally:
        p.kill()
        p.wait()
    return files[:MAX_FILES]


def exclude_path(root):
    out = git(root, "rev-parse", "--git-path", "info/exclude")
    if not out or not out.strip():
        return None
    p = Path(out.strip())
    return p if p.is_absolute() else root / p


# ---------------------------------------------------------------- detection

def collect_deps(root, files):
    npm, py, cargo = set(), set(), set()
    base = os.path.basename
    for f in [f for f in files if base(f) == "package.json"][:MAX_MANIFESTS]:
        try:
            d = json.loads(safe_read(root / f) or "null")
        except ValueError:
            continue
        for k in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            npm.update(k2 for k2 in as_dict(as_dict(d).get(k)) if isinstance(k2, str))
    for f in [f for f in files if base(f) == "pyproject.toml"][:MAX_MANIFESTS]:
        d = toml(safe_read(root / f))
        proj = as_dict(d.get("project"))
        specs = as_list(proj.get("dependencies"))[:]
        for v in as_dict(proj.get("optional-dependencies")).values():
            specs += as_list(v)
        for v in as_dict(d.get("dependency-groups")).values():
            specs += as_list(v)
        poetry = as_dict(as_dict(d.get("tool")).get("poetry"))
        names = list(as_dict(poetry.get("dependencies"))) + list(as_dict(poetry.get("dev-dependencies")))
        for g in as_dict(poetry.get("group")).values():
            names += list(as_dict(as_dict(g).get("dependencies")))
        specs += names
        for s in specs:
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", s) if isinstance(s, str) else None
            if m:
                py.add(norm_py(m.group(1)))
    for f in [f for f in files if fnmatch.fnmatch(base(f), "requirements*.txt") or base(f) == "Pipfile"][:MAX_MANIFESTS]:
        if base(f) == "Pipfile":
            d = toml(safe_read(root / f))
            py.update(norm_py(n) for k in ("packages", "dev-packages") for n in as_dict(d.get(k)) if isinstance(n, str))
            continue
        for line in safe_read(root / f).splitlines():
            m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
            if m and not line.lstrip().startswith(("#", "-")):
                py.add(norm_py(m.group(1)))
    for f in [f for f in files if base(f) == "Cargo.toml"][:MAX_MANIFESTS]:
        d = toml(safe_read(root / f))
        tables = [d, as_dict(d.get("workspace"))] + [as_dict(t) for t in as_dict(d.get("target")).values()]
        for t in tables:
            for k in ("dependencies", "dev-dependencies", "build-dependencies"):
                cargo.update(n for n in as_dict(t.get(k)) if isinstance(n, str))
    return npm, py, cargo


def glob_hit(files, pattern):
    if "/" not in pattern:
        return any(fnmatch.fnmatch(os.path.basename(f), pattern) for f in files)
    alt = pattern[3:] if pattern.startswith("**/") else None
    return any(fnmatch.fnmatch(f, pattern) or (alt and fnmatch.fnmatch(f, alt)) for f in files)


def detect(root, cfg):
    ignore = [g for g in as_list(cfg.get("ignore")) if isinstance(g, str)]
    files = [f for f in list_files(root, "-co", "--exclude-standard")
             if not any(fnmatch.fnmatch(f, g) or fnmatch.fnmatch(f, g[3:]) for g in ignore)]
    ext_count = {}
    for f in files:
        e = os.path.splitext(f)[1].lower()
        ext_count[e] = ext_count.get(e, 0) + 1
    npm, py, cargo = collect_deps(root, files)
    hits = []
    for st in as_list(cfg.get("stacks")):
        w = as_dict(as_dict(st).get("when"))
        ext_min = st.get("ext_min", cfg.get("ext_min", 1))
        ok = (any(glob_hit(files, g) for g in as_list(w.get("glob")))
              or sum(ext_count.get(e, 0) for e in as_list(w.get("ext"))) >= ext_min
              or any(n in npm for n in as_list(w.get("npm")))
              or any(norm_py(n) in py for n in as_list(w.get("py")) if isinstance(n, str))
              or any(n in cargo for n in as_list(w.get("cargo"))))
        t = as_dict(w.get("text"))
        if not ok and t:
            names = set(as_list(t.get("files")))
            targets = [f for f in files if os.path.basename(f) in names][:MAX_TEXT_FILES]
            blob = "\n".join(safe_read(root / f) for f in targets).lower()
            ok = any(isinstance(s, str) and s.lower() in blob for s in as_list(t.get("any")))
        if ok:
            hits.append(st)
    return hits


def library_path(cfg):
    """First existing library among `source` (a path or a list of paths)."""
    raw = cfg.get("source", "")
    cands = [c for c in (raw if isinstance(raw, list) else [raw]) if isinstance(c, str) and c]
    paths = [Path(os.path.expandvars(os.path.expanduser(
        c.replace("${CLAUDE_CONFIG_DIR}", str(CONFIG_DIR)).replace("${AUTO_SKILLS_HOME}", str(DATA_DIR))))).resolve()
        for c in cands]
    return next((p for p in paths if p.is_dir()), paths[0] if paths else Path("/nonexistent"))


def desired(cfg, hits):
    want = {k: set() for k in KINDS}
    if hits:  # baseline applies only where at least one stack matched
        for k in KINDS:
            want[k].update(as_list(as_dict(cfg.get("baseline")).get(k)))
    for st in hits:
        for k in KINDS:
            want[k].update(as_list(st.get(k)))
    if cfg.get("shared_skills", True):  # every skill is also linked into .agents/skills
        want["shared"] |= want["skills"]
    return want


# ---------------------------------------------------------------- state (outside the repo)

def state_file(root):
    return STATE_DIR / (hashlib.sha256(str(root).encode()).hexdigest()[:24] + ".json")


def load_state(root):
    p = state_file(root)
    b = safe_read_bytes(p)
    if b is None and LEGACY_DIR is not None:
        b = safe_read_bytes(LEGACY_DIR / "state" / p.name)
    if b is None:
        return None
    try:
        s = json.loads(b)
    except ValueError:
        return None
    if not isinstance(s, dict) or s.get("root") != str(root):
        return None
    links = {k: {n: t for n, t in as_dict(as_dict(s.get("links")).get(k)).items()
                 if valid_name(n) and (isinstance(t, str) or (isinstance(t, list) and t and all(isinstance(x, str) for x in t)))}
             for k in LINK_KINDS}
    def ok_hash(h):
        return isinstance(h, str) or (isinstance(h, list) and h and all(isinstance(x, str) for x in h))
    rules = {n: {f: h for f, h in as_dict(files).items() if isinstance(f, str) and RULE_FILE_RE.match(f) and ok_hash(h)}
             for n, files in as_dict(s.get("rules")).items() if valid_name(n)}
    return {"links": links, "rules": rules, "stacks": as_list(s.get("stacks"))}


def owns(record, digest):
    """A record (rule hash or link target) is one value, or mid-change a list of acceptable ones."""
    return digest is not None and (digest == record or (isinstance(record, list) and digest in record))


def save_state(root, st):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    data = dict(st, root=str(root), version=2, updated=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    atomic_write(state_file(root), (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


# ---------------------------------------------------------------- repo-side paths

def real_dir_or_absent(p):
    """True if p is a real directory or does not exist; never a symlink or a file."""
    try:
        m = os.lstat(p).st_mode
    except FileNotFoundError:
        return True
    return stat.S_ISDIR(m)


DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def open_dir(root_fd, rel, create=False):
    """Open root/rel as a directory fd, one component at a time, never following a
    symlink. Every later operation is relative to this fd, so swapping a directory
    for a symlink after the check cannot redirect it."""
    fd = os.dup(root_fd)
    try:
        for part in Path(rel).parts:
            try:
                nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, dir_fd=fd)
                nfd = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except OSError as e:
        os.close(fd)
        if isinstance(e, FileNotFoundError) and not create:
            raise
        raise Unsafe(f"{rel} is a symlink or not a directory") from None


def lstat_at(name, dir_fd):
    try:
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def do_ops(root, deletes, create_links, create_rules):
    """Execute the plan through directory fds, re-checking ownership right before each change."""
    root_fd = os.open(str(root), DIR_FLAGS)

    def in_parent(rel, create):
        try:
            return open_dir(root_fd, str(Path(rel).parent), create)
        except FileNotFoundError:
            return None

    try:
        for kind, rel, expect in deletes:
            name = Path(rel).name
            if kind == "rmdir":
                pfd = in_parent(rel, False)
                if pfd is not None:
                    try:
                        os.rmdir(name, dir_fd=pfd)
                    except OSError:
                        pass  # not empty, or not a directory: leave it
                    finally:
                        os.close(pfd)
                continue
            pfd = in_parent(rel, False)
            if pfd is None:
                continue
            try:
                st = lstat_at(name, pfd)
                if st is None:
                    continue
                if kind == "link" and stat.S_ISLNK(st.st_mode) and os.readlink(name, dir_fd=pfd) == expect:
                    os.unlink(name, dir_fd=pfd)
                elif kind == "file" and stat.S_ISREG(st.st_mode) and owns(expect, sha_file(name, dir_fd=pfd)):
                    os.unlink(name, dir_fd=pfd)
            finally:
                os.close(pfd)
        for rel, target in create_links:
            pfd = in_parent(rel, True)
            try:
                if lstat_at(Path(rel).name, pfd) is None:
                    os.symlink(target, Path(rel).name, dir_fd=pfd)
            finally:
                os.close(pfd)
        for rel, data, expect in create_rules:
            name = Path(rel).name
            pfd = in_parent(rel, True)
            try:
                tmp = f".{name}.auto-skills-{os.getpid()}"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644,
                             dir_fd=pfd)
                try:
                    with os.fdopen(fd, "wb") as fh:  # stage and fsync first ...
                        fh.write(data)
                        fh.flush()
                        os.fsync(fh.fileno())
                    if expect is None:
                        # ... then publish without ever replacing a file that appeared meanwhile
                        try:
                            os.link(tmp, name, src_dir_fd=pfd, dst_dir_fd=pfd, follow_symlinks=False)
                        except FileExistsError:
                            pass
                    else:
                        st = lstat_at(name, pfd)  # ... and re-check ownership right before the swap
                        if st is not None and stat.S_ISREG(st.st_mode) and sha_file(name, dir_fd=pfd) == expect:
                            os.replace(tmp, name, src_dir_fd=pfd, dst_dir_fd=pfd)
                finally:
                    try:
                        os.unlink(tmp, dir_fd=pfd)
                    except OSError:
                        pass
            finally:
                os.close(pfd)
    finally:
        os.close(root_fd)


def tracked_managed(root):
    """Tracked paths under .claude/ and .agents/ plus every directory above them.
    Fails closed: if git cannot answer, nothing is changed."""
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", ".claude", ".agents"],
                           capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise Unsafe("could not list tracked files") from None
    if r.returncode != 0:
        raise Unsafe("git could not list tracked files")
    files = [f.decode("utf-8", "replace") for f in r.stdout.split(b"\0") if f]
    if len(files) >= MAX_FILES:
        raise Unsafe("too many tracked files under .claude/ and .agents/ to check safely")
    tracked = set()
    for t in files:
        parts = t.split("/")
        tracked.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return tracked


def dest_rel(kind, name):
    if kind == "skills":
        return f".claude/skills/{name}"
    if kind == "shared":
        return f".agents/skills/{name}"
    if kind == "agents":
        return f".claude/agents/{name}.md"
    return f".claude/rules/ecc-{name}"


def src_path(src, kind, name):
    if kind in ("skills", "shared"):
        return src / "skills" / name
    if kind == "agents":
        return src / "agents" / f"{name}.md"
    return src / "rules" / name


def verify_ignored(root, paths):
    if not paths:
        return
    try:
        r = subprocess.run(["git", "-C", str(root), "check-ignore", "--no-index", "-z", "--stdin"],
                           input="\0".join(paths) + "\0", capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise Unsafe("could not verify git exclusions") from None
    if r.returncode not in (0, 1):
        raise Unsafe("git check-ignore failed")
    ignored = {p for p in r.stdout.split("\0") if p}
    missing = [p for p in paths if p not in ignored]
    if missing:
        raise Unsafe(f"git would not ignore {missing[0]} (a later exclude rule overrides it?)")


def update_exclude(root, rels, checks):
    """Union `rels` into the managed block of the repo's info/exclude, then verify with git
    that every path in `checks` is ignored. Locked per exclude file (worktrees share it)."""
    path = exclude_path(root)
    if path is None:
        raise Unsafe("cannot locate .git/info/exclude")
    if not real_dir_or_absent(path.parent) or path.is_symlink():
        raise Unsafe("info/exclude (or its directory) is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    with Lock(path.parent / ".auto-skills.lock"):
        _update_exclude_locked(path, rels)
    verify_ignored(root, checks)


def _update_exclude_locked(path, rels):
    if path.is_symlink():
        raise Unsafe("info/exclude is a symlink")
    if path.exists():
        raw = safe_read_bytes(path, limit=4 * 1024 * 1024)
        if raw is None:
            raise Unsafe("info/exclude is not a regular file or is too large to rewrite safely")
        text = raw.decode("utf-8", "surrogateescape")
    else:
        raw, text = b"", ""
    old = set()
    head, tail = text, ""
    if EXCLUDE_BEGIN in text:
        head, rest = text.split(EXCLUDE_BEGIN, 1)
        body, _, tail = rest.partition(EXCLUDE_END)
        old = {l for l in body.splitlines() if l.strip()}
    entries = sorted(old | {"/" + r for r in rels})
    if not entries or entries == sorted(old):
        return
    block = "\n".join([EXCLUDE_BEGIN, *entries, EXCLUDE_END]) + "\n"
    new = (head.rstrip("\n") + "\n" if head.strip() else "") + block + tail.lstrip("\n")
    current = safe_read_bytes(path, limit=4 * 1024 * 1024) if path.exists() else b""
    if current != raw:
        raise Unsafe("info/exclude changed while updating it")
    atomic_write(path, new.encode("utf-8", "surrogateescape"))


# ---------------------------------------------------------------- apply

def apply(path, dry_run=False):
    root = repo_root(path)
    if root is None or root == Path.home().resolve() or os.environ.get("AUTO_SKILLS", "").lower() == "off":
        return None
    if os.path.lexists(root / OFF_FILE):
        return {"root": str(root), "off": True}
    cfg, _ = load_map()
    src = library_path(cfg)

    with Lock(DATA_DIR / ".apply.lock"):
        hits = detect(root, cfg)
        stacks = [h.get("id", "?") for h in hits]
        prev = load_state(root)
        if not src.is_dir():
            return {"root": str(root), "stacks": stacks, "missing_library": str(src)}
        want = desired(cfg, hits)
        if prev is None and not any(want.values()):
            return {"root": str(root), "stacks": stacks, "added": [], "removed": [], "skipped": []}
        prev = prev or {"links": {k: {} for k in LINK_KINDS}, "rules": {}}
        tracked = tracked_managed(root)
        added, removed, skipped = [], [], []
        new = {"links": {k: {} for k in LINK_KINDS}, "rules": {}, "stacks": stacks}
        create_links, create_rules, deletes = [], [], []

        # --- plan symlinks
        for kind in LINK_KINDS:
            for name in sorted(want[kind]):
                if not valid_name(name):
                    skipped.append(f"{kind}/{name!r} (invalid name)")
                    continue
                target = str(src_path(src, kind, name))
                rel = dest_rel(kind, name)
                dest = root / rel
                if not os.path.exists(target):
                    skipped.append(f"{kind}/{name} (not in library)")
                    continue
                if rel in tracked:
                    skipped.append(f"{kind}/{name} (path is tracked by git)")
                    continue
                recorded = prev["links"][kind].get(name)
                if os.path.lexists(dest):
                    current = os.readlink(dest) if dest.is_symlink() else None
                    if current == target and owns(recorded, current):
                        new["links"][kind][name] = target
                    elif owns(recorded, current):
                        deletes.append(("link", rel, current))  # ours, library moved: relink
                        create_links.append((rel, target))
                        new["links"][kind][name] = target
                    else:
                        skipped.append(f"{kind}/{name} (something else is already there)")
                    continue
                create_links.append((rel, target))
                new["links"][kind][name] = target
                added.append(f"{kind}/{name}")
            for name, recorded in prev["links"][kind].items():
                if name in new["links"][kind]:
                    continue
                rel = dest_rel(kind, name)
                dest = root / rel
                if rel in tracked:
                    skipped.append(f"{kind}/{name} (now tracked by git; left in place)")
                elif dest.is_symlink() and owns(recorded, os.readlink(dest)):
                    deletes.append(("link", rel, os.readlink(dest)))
                    removed.append(f"{kind}/{name}")

        # --- plan rule copies
        for name in sorted(want["rules"]):
            if not valid_name(name):
                skipped.append(f"rules/{name!r} (invalid name)")
                continue
            sdir, rel_dir = src_path(src, "rules", name), dest_rel("rules", name)
            ddir = root / rel_dir
            if not sdir.is_dir():
                skipped.append(f"rules/{name} (not in library)")
                continue
            if not real_dir_or_absent(ddir):
                skipped.append(f"rules/{name} (a symlink or file is already there)")
                continue
            old = prev["rules"].get(name, {})
            if ddir.exists() and name not in prev["rules"]:
                skipped.append(f"rules/{name} (your own directory is already there)")
                continue
            files = {}
            for sf in sorted(sdir.glob("*.md")):
                if not RULE_FILE_RE.match(sf.name):
                    continue
                rel, df = f"{rel_dir}/{sf.name}", ddir / sf.name
                data = safe_read_bytes(sf, limit=MAX_RULE)
                if data is None:
                    skipped.append(f"rules/{name}/{sf.name} (library file unreadable or too large)")
                    if sf.name in old:
                        files[sf.name] = old[sf.name]
                    continue
                h = hashlib.sha256(data).hexdigest()
                if rel in tracked:
                    skipped.append(f"rules/{name}/{sf.name} (tracked by git)")
                    if sf.name in old:
                        files[sf.name] = old[sf.name]  # keep the record; never delete or refresh it
                    continue
                if os.path.lexists(df):
                    cur = sha_file(df) if not df.is_symlink() else None
                    if owns(old.get(sf.name), cur):
                        files[sf.name] = h
                        if cur != h:
                            create_rules.append((rel, data, cur))  # refresh our unedited copy
                    elif cur == h and sf.name in old:
                        files[sf.name] = h
                    else:
                        if sf.name in old:
                            files[sf.name] = old[sf.name]  # keep tracking; never overwrite edits
                        skipped.append(f"rules/{name}/{sf.name} (edited or not ours; left alone)")
                    continue
                create_rules.append((rel, data, None))
                files[sf.name] = h
            for fname, oh in old.items():  # files dropped upstream
                if fname not in files:
                    df = ddir / fname
                    if f"{rel_dir}/{fname}" not in tracked and not df.is_symlink() and owns(oh, sha_file(df)):
                        deletes.append(("file", f"{rel_dir}/{fname}", oh))
            new["rules"][name] = files
            if name not in prev["rules"]:
                added.append(f"rules/{name}")
        for name, old in prev["rules"].items():
            if name in new["rules"]:
                continue
            rel_dir, kept = dest_rel("rules", name), {}
            for fname, oh in old.items():
                df = root / rel_dir / fname
                if f"{rel_dir}/{fname}" in tracked:
                    kept[fname] = oh
                elif not df.is_symlink() and owns(oh, sha_file(df)):
                    deletes.append(("file", f"{rel_dir}/{fname}", oh))
                elif os.path.lexists(df):
                    kept[fname] = oh
            if not kept:
                deletes.append(("rmdir", rel_dir, None))
            if kept:
                new["rules"][name] = kept
                skipped.append(f"rules/{name} (kept files you edited or git tracks)")
            else:
                removed.append(f"rules/{name}")

        result = {"root": str(root), "stacks": stacks, "added": added, "removed": removed, "skipped": skipped}
        changed = bool(create_links or create_rules or deletes) or prev.get("links") != new["links"] \
            or prev.get("rules") != new["rules"] or prev.get("stacks") != new["stacks"]
        if dry_run or not changed:
            return result

        # 1. exclude and verify with git, 2. journal intent (so an interrupted run can
        # recognise its own artifacts next time), 3. mutate via directory fds, 4. record.
        excl = [dest_rel(k, n) for k in LINK_KINDS for n in new["links"][k]] \
            + [dest_rel("rules", n) + "/" for n in new["rules"]]
        checks = [r for r, _ in create_links] + [r for r, _, _ in create_rules]
        update_exclude(root, excl, checks)
        def both(a, b):
            if a is None or a == b:
                return b
            return sorted({*(a if isinstance(a, list) else [a]), *(b if isinstance(b, list) else [b])})
        intent = {"links": {k: {n: both(prev["links"].get(k, {}).get(n), t) for n, t in
                                dict(prev["links"].get(k, {}), **new["links"][k]).items()}
                            for k in LINK_KINDS},
                  "rules": {n: {f: both(prev["rules"].get(n, {}).get(f), h) for f, h in
                                dict(prev["rules"].get(n, {}), **new["rules"].get(n, {})).items()}
                            for n in set(prev["rules"]) | set(new["rules"])},
                  "stacks": stacks}
        save_state(root, intent)
        do_ops(root, deletes, create_links, create_rules)
        save_state(root, new)
        return result


# ---------------------------------------------------------------- settings / hook install

def settings_path():
    return CONFIG_DIR / "settings.json"


def read_json(path):
    b = safe_read_bytes(path, limit=8 * 1024 * 1024)
    if b is None:
        return None
    try:
        return json.loads(b)
    except ValueError:
        return None


def plugin_enabled(root=None):
    """Effective auto-skills plugin state across user, project and local settings."""
    paths = [settings_path()]
    if root is not None:
        paths += [root / ".claude/settings.json", root / ".claude/settings.local.json"]
    state = False
    for p in paths:
        for k, v in as_dict(as_dict(read_json(p)).get("enabledPlugins")).items():
            if isinstance(k, str) and k.startswith("auto-skills@"):
                state = bool(v)
    return state


AGENTS = ("claude", "codex", "pi")
PI_MARK = "// auto-skills:managed"
PI_TEMPLATE = HERE.parent / "assets" / "pi-extension.ts"


def hook_command(agent):
    flag = "" if agent == "claude" else f" --agent {agent}"
    return (f'f={shlex.quote(str(Path(__file__).resolve()))}; [ -f "$f" ] && python3 -I "$f" hook{flag}; '
            f"exit 0 {HOOK_MARK}")


def detected_agents():
    found = []
    if CONFIG_DIR.is_dir() or shutil.which("claude"):
        found.append("claude")
    if CODEX_DIR.is_dir() or shutil.which("codex"):
        found.append("codex")
    if PI_DIR.is_dir() or shutil.which("pi"):
        found.append("pi")
    return found


def backup_bytes(path, orig, mode):
    stamp, n = time.strftime("%Y%m%d%H%M%S"), 0
    backup = path.with_name(f"{path.name}.bak-auto-skills-{stamp}")
    while os.path.lexists(backup):
        n += 1
        backup = path.with_name(f"{path.name}.bak-auto-skills-{stamp}-{n}")
    atomic_write(backup, orig, mode)
    print(f"  backed up {path} to {backup.name}")


def edit_json_hooks(path, install, agent):
    """Add/remove our SessionStart entry in a Claude-format hooks file (Claude settings.json
    or Codex hooks.json). Locked, exact-byte backup, change detection, atomic write."""
    with Lock(DATA_DIR / f".{agent}-hooks.lock"):
        orig = safe_read_bytes(path, limit=8 * 1024 * 1024) if os.path.lexists(path) else b""
        if orig is None:
            print(f"  {path} is not a regular readable file (or is over 8 MB); not touching it.")
            return 1
        try:
            settings = json.loads(orig) if orig.strip() else {}
        except ValueError:
            print(f"  {path} is not valid JSON; not touching it.")
            return 1
        hooks = settings.setdefault("hooks", {}) if isinstance(settings, dict) else None
        starts = hooks.setdefault("SessionStart", []) if isinstance(hooks, dict) else None
        if not isinstance(starts, list) or not all(isinstance(e, dict) and isinstance(e.get("hooks", []), list) for e in starts):
            print(f"  unexpected hooks structure in {path}; not touching it.")
            return 1
        cmd_of = lambda h: str(h.get("command", "")).rstrip() if isinstance(h, dict) else ""
        ours = lambda h: cmd_of(h).endswith(HOOK_MARK)
        tomb = lambda h: cmd_of(h).endswith(TOMB_MARK)
        present = any(ours(h) for e in starts for h in e.get("hooks", []))
        if install and agent == "claude" and plugin_enabled():
            print("  claude: the auto-skills plugin is enabled and already runs this hook; nothing to do.")
            return 0
        if install == present:
            print(f"  {agent}: hook {'already' if present else 'not'} registered in {path}.")
            return 0
        placeholder = False
        real = {"type": "command", "command": hook_command(agent), "timeout": 20}
        if install:
            slot = next(((e, i) for e in starts for i, h in enumerate(e.get("hooks", [])) if tomb(h)), None)
            if slot:  # reuse our old slot so no other hook moves
                slot[0]["hooks"][slot[1]] = real
            else:     # appending never moves other hooks either
                starts.append({"hooks": [real]})
        elif agent == "codex":
            # Codex keys each hook's approval by its position (file:event:group:handler).
            # Removing an entry that has hooks after it would move them and invalidate
            # their approvals, so in that case leave an inert placeholder in our slot.
            for gi, e in enumerate(starts):
                hs = e.get("hooks", [])
                for hi, h in enumerate(hs):
                    if not ours(h):
                        continue
                    later_sibling = hi < len(hs) - 1
                    later_group = gi < len(starts) - 1
                    if later_sibling or (len(hs) == 1 and later_group):
                        hs[hi] = dict(TOMBSTONE)
                        placeholder = True
                    else:
                        hs[hi] = None
                e["hooks"] = [h for h in hs if h is not None]
            while starts and not starts[-1].get("hooks"):  # trailing empty group: nothing after it
                starts.pop()
        else:
            kept = []
            for e in starts:
                hs = [h for h in e.get("hooks", []) if not ours(h)]
                if hs or not e.get("hooks"):
                    kept.append(dict(e, hooks=hs) if "hooks" in e else e)
            hooks["SessionStart"] = kept
        mode = stat.S_IMODE(os.stat(path).st_mode) if path.exists() else 0o600
        if orig:
            backup_bytes(path, orig, mode)
        current = safe_read_bytes(path, limit=8 * 1024 * 1024) if os.path.lexists(path) else b""
        if current != orig:
            print(f"  {path} changed while editing; nothing written. Run the command again.")
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, (json.dumps(settings, indent=2) + "\n").encode(), mode)
    print(f"  {agent}: {'registered' if install else 'removed'} the SessionStart hook in {path}.")
    if placeholder:
        print("  codex: other hooks come after it, so an inert placeholder (`exit 0`) keeps its slot and their "
              "approvals stay valid. Codex may list the placeholder for review; approving it is harmless.")
    if install and agent == "codex":
        cfg = safe_read(CODEX_DIR / "config.toml")
        if not re.search(r"(?m)^\s*hooks\s*=\s*true", cfg):
            print("  codex: hooks are off. Add `hooks = true` under `[features]` in "
                  f"{CODEX_DIR / 'config.toml'} to turn them on.")
        print("  codex: Codex runs a new hook only after you approve it; it will ask on its next start.")
    return 0


def edit_pi(install):
    dest = PI_DIR / "extensions" / "auto-skills.ts"
    exists = os.path.lexists(dest)
    ours = exists and not dest.is_symlink() and PI_MARK in safe_read(dest)
    if install:
        if exists and not ours:
            print(f"  pi: {dest} exists and is not ours; not touching it.")
            return 1
        text = PI_TEMPLATE.read_text().replace("__AUTO_SKILLS_SCRIPT__", json.dumps(str(Path(__file__).resolve())))
        if ours and safe_read(dest) == text:
            print(f"  pi: extension already installed at {dest}.")
            return 0
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(dest, text.encode(), 0o644)
        print(f"  pi: installed the session_start extension at {dest}.")
    else:
        if not ours:
            print(f"  pi: no auto-skills extension at {dest}.")
            return 0
        dest.unlink()
        print(f"  pi: removed {dest}.")
    return 0


def edit_hooks(install, agents):
    rc = 0
    for agent in agents:
        if agent == "claude":
            rc |= edit_json_hooks(settings_path(), install, "claude")
        elif agent == "codex":
            rc |= edit_json_hooks(CODEX_DIR / "hooks.json", install, "codex")
        elif agent == "pi":
            rc |= edit_pi(install)
    print("Takes effect in each agent's next session.")
    return rc


# ---------------------------------------------------------------- CLI

def summary(r):
    if r is None:
        return "not a git repo (or disabled)"
    if r.get("off"):
        return f"{r['root']}: opted out ({OFF_FILE})"
    if r.get("error"):
        return f"{r['root']}: {r['error']}"
    if "missing_library" in r:
        return (f"{r['root']}: stacks={','.join(r['stacks']) or '-'}; skill library not found at "
                f"{r['missing_library']}. Add one: `claude plugin marketplace add affaan-m/ECC` (Claude Code), or "
                "`git clone --depth 1 https://github.com/affaan-m/ECC ~/.agents/auto-skills/library/ecc` (any agent)")
    s = f"{r['root']}: stacks={','.join(r['stacks']) or '-'}"
    for k in ("added", "removed", "skipped"):
        if r.get(k):
            s += f"\n  {k}: " + ", ".join(r[k])
    return s


def safe_apply(path, dry_run):
    try:
        return apply(path, dry_run)
    except Unsafe as e:
        root = repo_root(path)
        return {"root": str(root or path), "error": f"left alone: {e}"}


def run_hook(agent="claude"):
    def on_alarm(*_):
        raise OverBudget("time budget exceeded")
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, on_alarm)
        signal.alarm(HOOK_BUDGET_S)
    try:
        try:
            payload = json.loads(sys.stdin.read(1024 * 1024) or "null")
        except ValueError:
            payload = None
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
        cwd = cwd if isinstance(cwd, str) and cwd else os.getcwd()
        if agent == "claude" and not os.environ.get("CLAUDE_PLUGIN_ROOT") and plugin_enabled(repo_root(cwd)):
            return 0  # Claude's skill-only hook defers to the plugin's own hook
        r = safe_apply(cwd, False)
        if r and r.get("missing_library") and r.get("stacks"):
            msg = ("auto-skills detected stacks " + ", ".join(r["stacks"]) + " but its skill library is missing at "
                   + r["missing_library"] + ". Tell the user once how to add it: either "
                   "`claude plugin marketplace add affaan-m/ECC` (Claude Code users; marketplace only, do not "
                   "install the ECC plugin), or `git clone --depth 1 https://github.com/affaan-m/ECC "
                   "~/.agents/auto-skills/library/ecc` (any agent).")
        elif r and (r.get("added") or r.get("removed")):
            new_skills = [a.split("/", 1)[1] for a in r["added"] if a.startswith("skills/")]
            msg = ("auto-skills scanned this repo (stacks: " + (", ".join(r["stacks"]) or "none") + "). "
                   + ("Linked: " + ", ".join(r["added"]) + ". " if r["added"] else "")
                   + ("Removed: " + ", ".join(r["removed"]) + ". " if r["removed"] else "")
                   + ("Most agents pick up new skills from their next session. In this session, when one "
                      "is relevant, read its file directly: "
                      + ", ".join(f".agents/skills/{s}/SKILL.md" for s in new_skills) + ". " if new_skills else "")
                   + "Links live in .claude/ and .agents/ and are git-excluded.")
        else:
            return 0
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}))
    except Exception as e:  # a hook must never break session start
        print(f"auto-skills: {e}", file=sys.stderr)
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    return 0


def worktree_paths(root):
    """Yield the worktrees that exist and belong to root's repository, most recently modified first."""
    common = git_path(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    listing = git_bytes(root, "worktree", "list", "--porcelain", "-z")  # -z: a path may hold a newline
    if not common or listing is None:
        return
    common = os.path.realpath(common)
    found = []
    for field in os.fsdecode(listing).split("\0"):
        path = field[len("worktree "):] if field.startswith("worktree ") else ""
        try:
            if os.path.isabs(path) and os.path.isdir(path):
                found.append((os.stat(path).st_mtime, path))
        except OSError:
            continue
    for _, path in sorted(found, reverse=True):
        # A registration can outlive its directory, and the path can be reused by another repo.
        # apply() works on repo_root(path), so that has to be this very directory too.
        own = git_path(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if own and os.path.realpath(own) == common and repo_root(path) == Path(path).resolve():
            yield path


def run_worktree_hook():
    """After a worktree command in Claude Code: link every worktree of the session's repo."""
    def on_alarm(*_):
        raise OverBudget("time budget exceeded")
    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, on_alarm)
        signal.alarm(HOOK_BUDGET_S)
    try:
        start = os.environ.get("CLAUDE_PROJECT_DIR")
        if not start:
            try:
                payload = json.loads(sys.stdin.read(1024 * 1024) or "null")
            except ValueError:
                payload = None
            cwd = payload.get("cwd") if isinstance(payload, dict) else None
            start = cwd if isinstance(cwd, str) and cwd else os.getcwd()
        root = repo_root(start)
        for path in worktree_paths(root) if root else ():
            try:
                safe_apply(path, False)
            except OSError as e:  # one bad worktree must not cost the others their links
                print(f"auto-skills: {path}: {e}", file=sys.stderr)
    except Exception as e:  # a hook must never break the tool call it follows
        print(f"auto-skills: {e}", file=sys.stderr)
    finally:
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    return 0


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    opt = lambda name: argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None
    if cmd == "hook":
        return run_hook(opt("--agent") or "claude")
    if cmd == "hook-worktrees":
        return run_worktree_hook()
    if cmd in ("install-hook", "uninstall-hook"):
        want = opt("--agent") or "detected"
        if want == "all":
            agents = list(AGENTS)
        elif want == "detected":
            agents = detected_agents()
        else:
            agents = [a.strip() for a in want.split(",") if a.strip()]
        bad = [a for a in agents if a not in AGENTS]
        if bad or not agents:
            print(f"--agent takes claude, codex, pi, all, or a comma list (got {want!r}; none detected?)")
            return 2
        print(("Installing" if cmd == "install-hook" else "Removing") + " the session-start hook for: " + ", ".join(agents))
        return edit_hooks(cmd == "install-hook", agents)
    rest = [a for a in argv[2:] if not a.startswith("--") and a not in (opt("--agent"),)]
    if cmd in ("apply", "status"):
        print(summary(safe_apply(rest[0] if rest else os.getcwd(), cmd == "status" or "--dry-run" in argv)))
        return 0
    if cmd == "map":
        print(load_map()[1])
        return 0
    if cmd == "scan-all":
        base = Path(rest[0] if rest else ".").expanduser()
        for d in sorted(p for p in base.iterdir() if p.is_dir() and (p / ".git").exists()):
            print(summary(safe_apply(d, "--apply" not in argv)))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
