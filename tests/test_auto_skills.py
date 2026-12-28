"""Adversarial tests for auto_skills.py. Run: python3 -I -m unittest discover -s tests"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/auto-skills/scripts/auto_skills.py"
MAP = {
    "source": "LIB",
    "ignore": ["**/docs/**"],
    "ext_min": 3,
    "baseline": {"skills": ["base-skill"], "agents": [], "rules": []},
    "stacks": [
        {"id": "go", "when": {"glob": ["go.mod"]}, "skills": ["golang-patterns"], "agents": ["go-reviewer"], "rules": ["golang"]},
        {"id": "python", "when": {"glob": ["pyproject.toml"]}, "skills": ["python-patterns"], "rules": ["python"]},
        {"id": "node", "when": {"glob": ["package.json"]}, "skills": ["node-skill"]},
    ],
}


def sh(*a, **kw):
    return subprocess.run(a, capture_output=True, text=True, **kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="as-test-"))
        self.cfg = self.tmp / "cfg"
        self.lib = self.tmp / "lib"
        for n in ("golang-patterns", "python-patterns", "node-skill", "base-skill"):
            (self.lib / "skills" / n).mkdir(parents=True)
            (self.lib / "skills" / n / "SKILL.md").write_text(f"---\nname: {n}\n---\n")
        (self.lib / "agents").mkdir()
        (self.lib / "agents/go-reviewer.md").write_text("agent\n")
        for lang in ("golang", "python"):
            (self.lib / "rules" / lang).mkdir(parents=True)
            (self.lib / "rules" / lang / "style.md").write_text(f"# {lang} style\n")
        m = dict(MAP, source=str(self.lib))
        self.mapfile = self.tmp / "map.json"
        self.mapfile.write_text(json.dumps(m))
        self.codex = self.tmp / "codex"
        self.pi = self.tmp / "pi"
        self.env = dict(os.environ, CLAUDE_CONFIG_DIR=str(self.cfg), AUTO_SKILLS_MAP=str(self.mapfile),
                        AUTO_SKILLS_HOME=str(self.cfg / "auto-skills"), CODEX_HOME=str(self.codex),
                        PI_CODING_AGENT_DIR=str(self.pi))
        self.env.pop("CLAUDE_PLUGIN_ROOT", None)
        self.env.pop("AUTO_SKILLS", None)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        sh("git", "-C", str(self.repo), "init", "-q")
        sh("git", "-C", str(self.repo), "config", "user.email", "t@t")
        sh("git", "-C", str(self.repo), "config", "user.name", "t")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cmd(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], input=stdin, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def apply(self):
        return self.run_cmd("apply", str(self.repo))

    def hook(self, payload=None):
        return self.run_cmd("hook", stdin=json.dumps(payload if payload is not None else {"cwd": str(self.repo)}))

    def snapshot(self, root):
        out = {}
        for p in sorted(Path(root).rglob("*")):
            if ".git" in p.parts:
                continue
            out[str(p)] = os.readlink(p) if p.is_symlink() else (p.read_bytes() if p.is_file() else "dir")
        return out


class TestNormal(Base):
    def test_links_copies_excludes_and_state_outside_repo(self):
        (self.repo / "go.mod").write_text("module x\n")
        r = self.apply()
        self.assertIn("stacks=go", r.stdout)
        self.assertTrue((self.repo / ".claude/skills/golang-patterns").is_symlink())
        self.assertTrue((self.repo / ".claude/skills/base-skill").is_symlink())
        self.assertTrue((self.repo / ".claude/agents/go-reviewer.md").is_symlink())
        rule = self.repo / ".claude/rules/ecc-golang/style.md"
        self.assertTrue(rule.is_file() and not rule.is_symlink())
        self.assertFalse((self.repo / ".claude/.auto-skills.json").exists())
        self.assertTrue(list((self.cfg / "auto-skills/state").glob("*.json")))
        self.assertEqual(sh("git", "-C", str(self.repo), "status", "--porcelain").stdout.strip(), "?? go.mod")

    def test_idempotent_no_writes_on_rerun(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        state = next((self.cfg / "auto-skills/state").glob("*.json"))
        excl = self.repo / ".git/info/exclude"
        before = (state.stat().st_mtime_ns, excl.stat().st_mtime_ns, self.snapshot(self.repo))
        self.apply()
        self.assertEqual(before, (state.stat().st_mtime_ns, excl.stat().st_mtime_ns, self.snapshot(self.repo)))

    def test_stack_change_removes_own_and_keeps_edited_rule(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        (self.repo / ".claude/rules/ecc-golang/style.md").write_text("mine\n")
        (self.repo / "go.mod").unlink()
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        self.apply()
        self.assertFalse(os.path.lexists(self.repo / ".claude/skills/golang-patterns"))
        self.assertEqual((self.repo / ".claude/rules/ecc-golang/style.md").read_text(), "mine\n")
        self.assertTrue((self.repo / ".claude/skills/python-patterns").is_symlink())
        snap = self.snapshot(self.repo)
        self.apply()  # still idempotent with an edited, kept rule
        self.assertEqual(snap, self.snapshot(self.repo))

    def test_baseline_needs_a_matching_stack(self):
        (self.repo / "README.md").write_text("hi\n")
        self.apply()
        self.assertFalse((self.repo / ".claude").exists())


class TestHostileRepo(Base):
    def test_symlinked_dot_claude_is_not_written_through(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.repo / ".claude").symlink_to(outside)
        (self.repo / "go.mod").write_text("module x\n")
        r = self.apply()
        self.assertIn("left alone", r.stdout)
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_rules_dir_and_dangling_rule_file(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.repo / ".claude/rules").mkdir(parents=True)
        (self.repo / ".claude/rules/ecc-golang").symlink_to(outside)
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        self.assertEqual(list(outside.iterdir()), [])
        # dangling file symlink inside a real rules dir
        shutil.rmtree(self.repo / ".claude")
        (self.repo / ".claude/rules/ecc-golang").mkdir(parents=True)
        victim = self.tmp / "victim.txt"
        (self.repo / ".claude/rules/ecc-golang/style.md").symlink_to(victim)
        self.apply()
        self.assertFalse(victim.exists())

    def test_forged_in_repo_manifest_cannot_delete(self):
        readme = self.repo / "README.md"
        readme.write_text("precious\n")
        h = hashlib.sha256(readme.read_bytes()).hexdigest()
        (self.repo / ".claude/rules/ecc-x").mkdir(parents=True)
        (self.repo / ".claude/.auto-skills.json").write_text(json.dumps({
            "linked": {"rules": ["x"]}, "rule_files": {"ecc-x/../../../README.md": h}}))
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        self.assertEqual(readme.read_text(), "precious\n")

    def test_manifest_symlink_to_settings_is_not_overwritten(self):
        self.cfg.mkdir(parents=True)
        settings = self.cfg / "settings.json"
        settings.write_text('{"keep": true}\n')
        (self.repo / ".claude").mkdir()
        (self.repo / ".claude/.auto-skills.json").symlink_to(settings)
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        self.assertEqual(settings.read_text(), '{"keep": true}\n')

    def test_users_symlinks_are_never_deleted_or_adopted(self):
        mine = self.tmp / "my-rules"
        mine.mkdir()
        (self.repo / ".claude/rules").mkdir(parents=True)
        (self.repo / ".claude/rules/ecc-golang").symlink_to(mine)
        (self.repo / ".claude/skills").mkdir(parents=True)
        (self.repo / ".claude/skills/golang-patterns").symlink_to(self.lib / "skills/golang-patterns")
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        (self.repo / "go.mod").unlink()
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        self.apply()
        self.assertTrue((self.repo / ".claude/rules/ecc-golang").is_symlink())
        self.assertTrue((self.repo / ".claude/skills/golang-patterns").is_symlink())

    def test_tracked_destination_is_skipped(self):
        d = self.repo / ".claude/skills/golang-patterns"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("team version\n")
        (self.repo / "go.mod").write_text("module x\n")
        sh("git", "-C", str(self.repo), "add", "-A")
        sh("git", "-C", str(self.repo), "commit", "-qm", "init")
        r = self.apply()
        self.assertIn("tracked by git", r.stdout)
        self.assertEqual((d / "SKILL.md").read_text(), "team version\n")

    def test_unwritable_exclude_means_no_mutation(self):
        info = self.repo / ".git/info"
        info.mkdir(exist_ok=True)
        (info / "exclude").unlink(missing_ok=True)
        (info / "exclude").symlink_to(self.tmp / "elsewhere")
        (self.repo / "go.mod").write_text("module x\n")
        r = self.apply()
        self.assertIn("left alone", r.stdout)
        self.assertFalse((self.repo / ".claude").exists())

    def test_malformed_manifests_do_not_abort_detection(self):
        (self.repo / "go.mod").write_text("module x\n")
        (self.repo / "package.json").write_text("[]")
        (self.repo / "pyproject.toml").write_text("[project]\ndependencies = [1, 'django']\n")
        (self.repo / "Cargo.toml").write_text('workspace = "bad"\n')
        r = self.apply()
        self.assertIn("go", r.stdout)
        self.assertIn("python", r.stdout)

    def test_hook_is_fail_open(self):
        for payload in ([], "x", {"cwd": 5}, {"cwd": "/nonexistent"}):
            r = self.hook(payload)
            self.assertEqual(r.returncode, 0, (payload, r.stderr))

    def test_fifo_does_not_block(self):
        os.mkfifo(self.repo / "requirements.txt")
        (self.repo / "go.mod").write_text("module x\n")
        r = self.run_cmd("status", str(self.repo))
        self.assertEqual(r.returncode, 0)


INPROC = """
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location("auto_skills", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
repo, mode, outside = sys.argv[2], sys.argv[3], sys.argv[4]
orig_do_ops, orig_save = m.do_ops, m.save_state
calls = {"save": 0}
def crash_after_ops(root, st):
    calls["save"] += 1
    if calls["save"] == 2:
        raise SystemExit("simulated crash before final record")
    orig_save(root, st)
def swap_then_ops(root, *a):
    import shutil
    shutil.rmtree(os.path.join(repo, ".claude"), ignore_errors=True)
    os.symlink(outside, os.path.join(repo, ".claude"))
    orig_do_ops(root, *a)
def edit_then_ops(root, *a):
    with open(os.path.join(repo, ".claude/rules/ecc-golang/style.md"), "w") as fh:
        fh.write("edited mid-run\\n")
    orig_do_ops(root, *a)
def crash_before_ops(*a):
    raise SystemExit("simulated crash after intent, before any change")
real_symlink = os.symlink
def crash_on_symlink(*a, **k):
    raise SystemExit("simulated crash between delete and create")
if mode == "crash": m.save_state = crash_after_ops
if mode == "crash-before-ops": m.do_ops = crash_before_ops
if mode == "crash-mid": m.os.symlink = crash_on_symlink
if mode == "swap": m.do_ops = swap_then_ops
if mode == "edit": m.do_ops = edit_then_ops
print(m.summary(m.safe_apply(repo, False)))
"""


class TestRound2(Base):
    def inproc(self, mode, outside=""):
        return subprocess.run([sys.executable, "-I", "-B", "-c", INPROC, str(SCRIPT), str(self.repo), mode, str(outside)],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def test_cleanup_never_deletes_tracked_paths(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        sh("git", "-C", str(self.repo), "add", "-f", ".claude", "go.mod")
        sh("git", "-C", str(self.repo), "commit", "-qm", "track generated")
        (self.repo / "go.mod").unlink()
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        self.apply()
        self.assertTrue((self.repo / ".claude/skills/golang-patterns").is_symlink())
        self.assertTrue((self.repo / ".claude/rules/ecc-golang/style.md").is_file())

    def test_oversized_exclude_is_refused_not_truncated(self):
        excl = self.repo / ".git/info/exclude"
        excl.write_text("# big\n" + "x" * (5 * 1024 * 1024) + "\n/tail-entry\n")
        size = excl.stat().st_size
        (self.repo / "go.mod").write_text("module x\n")
        r = self.apply()
        self.assertIn("left alone", r.stdout)
        self.assertEqual(excl.stat().st_size, size)
        self.assertFalse((self.repo / ".claude").exists())

    def test_oversized_library_rule_is_not_partially_copied(self):
        (self.lib / "rules/golang/huge.md").write_bytes(b"x" * (4 * 1024 * 1024 + 10))
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        self.assertFalse((self.repo / ".claude/rules/ecc-golang/huge.md").exists())
        self.assertTrue((self.repo / ".claude/rules/ecc-golang/style.md").exists())

    def test_negated_exclusion_aborts_before_creating(self):
        (self.repo / ".git/info/exclude").write_text("!/.claude/skills/golang-patterns\n")
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()  # first run writes our block (after the negation, so it wins) -> fine
        self.assertEqual(sh("git", "-C", str(self.repo), "status", "--porcelain").stdout.strip(), "?? go.mod")
        shutil.rmtree(self.repo / ".claude")
        for f in (self.cfg / "auto-skills/state").glob("*.json"):
            f.unlink()
        excl = self.repo / ".git/info/exclude"
        excl.write_text(excl.read_text() + "!/.claude/skills/golang-patterns\n")  # negation AFTER our block
        r = self.apply()
        self.assertIn("would not ignore", r.stdout)
        self.assertFalse((self.repo / ".claude").exists())

    def test_interrupted_run_keeps_ownership(self):
        (self.repo / "go.mod").write_text("module x\n")
        r = self.inproc("crash")
        self.assertIn("simulated crash", r.stderr + r.stdout)
        self.assertTrue((self.repo / ".claude/skills/golang-patterns").is_symlink())
        self.apply()  # recovers
        (self.repo / "go.mod").unlink()
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        self.apply()
        self.assertFalse(os.path.lexists(self.repo / ".claude/skills/golang-patterns"))
        self.assertFalse((self.repo / ".claude/rules/ecc-golang").exists())

    def move_library(self, name):
        lib2 = self.tmp / name
        shutil.copytree(self.lib, lib2)
        m = json.loads(self.mapfile.read_text())
        m["source"] = str(lib2)
        self.mapfile.write_text(json.dumps(m))
        return lib2

    def test_library_move_interrupted_before_and_between_ops(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        link = self.repo / ".claude/skills/golang-patterns"
        for mode in ("crash-before-ops", "crash-mid"):
            lib2 = self.move_library("lib-" + mode)
            r = self.inproc(mode)
            self.assertIn("simulated crash", r.stderr + r.stdout, mode)
            self.apply()  # recovery converges on the new library
            self.assertEqual(os.readlink(link), str(lib2 / "skills/golang-patterns"), mode)
            # and ownership is intact: removing the stack removes the link
        (self.repo / "go.mod").unlink()
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        self.apply()
        self.assertFalse(os.path.lexists(link))

    def test_git_failure_blocks_cleanup(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        sh("git", "-C", str(self.repo), "add", "-f", ".claude", "go.mod")
        sh("git", "-C", str(self.repo), "commit", "-qm", "track generated")
        (self.repo / ".git/index").write_bytes(b"garbage")  # git can no longer list tracked files
        (self.repo / "go.mod").unlink()
        r = self.apply()
        self.assertIn("left alone", r.stdout)
        self.assertTrue((self.repo / ".claude/skills/golang-patterns").is_symlink())
        self.assertTrue((self.repo / ".claude/rules/ecc-golang/style.md").is_file())

    def test_directory_swapped_for_symlink_mid_run(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.repo / "go.mod").write_text("module x\n")
        r = self.inproc("swap", outside)
        self.assertIn("left alone", r.stdout)
        self.assertEqual(list(outside.iterdir()), [])

    def test_edit_between_plan_and_write_is_kept(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        (self.lib / "rules/golang/style.md").write_text("# golang style v2\n")  # plans a refresh
        self.inproc("edit")
        self.assertEqual((self.repo / ".claude/rules/ecc-golang/style.md").read_text(), "edited mid-run\n")

    def test_worktrees_share_exclude_and_stay_clean(self):
        (self.repo / "go.mod").write_text("module x\n")
        sh("git", "-C", str(self.repo), "add", "go.mod")
        sh("git", "-C", str(self.repo), "commit", "-qm", "init")
        wt = self.tmp / "wt"
        sh("git", "-C", str(self.repo), "worktree", "add", "-q", str(wt))
        self.apply()
        self.run_cmd("apply", str(wt))
        for d in (self.repo, wt):
            self.assertTrue((d / ".claude/skills/golang-patterns").is_symlink())
            self.assertEqual(sh("git", "-C", str(d), "status", "--porcelain").stdout.strip(), "")


class TestSettings(Base):
    def settings(self):
        return json.loads((self.cfg / "settings.json").read_text())

    def test_install_uninstall_preserves_siblings_and_backs_up_exact_bytes(self):
        self.cfg.mkdir(parents=True)
        orig = '{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo other"}]}]}}'
        (self.cfg / "settings.json").write_text(orig)
        self.run_cmd("install-hook", "--agent", "claude")
        backups = list(self.cfg.glob("settings.json.bak-auto-skills-*"))
        self.assertEqual(backups[0].read_text(), orig)
        # put our hook in the same group as an unrelated one
        s = self.settings()
        ours = s["hooks"]["SessionStart"].pop()["hooks"][0]
        s["hooks"]["SessionStart"][0]["hooks"].append(ours)
        (self.cfg / "settings.json").write_text(json.dumps(s))
        self.run_cmd("uninstall-hook", "--agent", "claude")
        self.assertEqual(self.settings()["hooks"]["SessionStart"],
                         [{"hooks": [{"type": "command", "command": "echo other"}]}])

    def test_invalid_settings_untouched(self):
        self.cfg.mkdir(parents=True)
        (self.cfg / "settings.json").write_text("{not json")
        r = self.run_cmd("install-hook", "--agent", "claude")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.cfg / "settings.json").read_text(), "{not json")

    def test_plugin_enabled_means_no_second_hook(self):
        self.cfg.mkdir(parents=True)
        (self.cfg / "settings.json").write_text('{"enabledPlugins": {"auto-skills@auto-skills": true}}')
        self.run_cmd("install-hook", "--agent", "claude")
        self.assertNotIn("hooks", self.settings())

    def test_generated_command_survives_apostrophe_path(self):
        weird = self.tmp / "it's here"
        weird.mkdir()
        shutil.copy(SCRIPT, weird / "auto_skills.py")
        subprocess.run([sys.executable, "-I", str(weird / "auto_skills.py"), "install-hook", "--agent", "claude"], env=self.env,
                       capture_output=True, text=True, check=True)
        cmd = self.settings()["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        (self.repo / "go.mod").write_text("module x\n")
        r = subprocess.run(["bash", "-c", cmd], input=json.dumps({"cwd": str(self.repo)}), env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.repo / ".claude/skills/golang-patterns").is_symlink())



class TestUniversal(Base):
    def test_skills_also_linked_for_other_agents(self):
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        shared = self.repo / ".agents/skills/golang-patterns"
        self.assertTrue(shared.is_symlink())
        self.assertEqual(os.readlink(shared), str(self.lib / "skills/golang-patterns"))
        self.assertEqual(sh("git", "-C", str(self.repo), "status", "--porcelain").stdout.strip(), "?? go.mod")
        (self.repo / "go.mod").unlink()
        self.apply()
        self.assertFalse(os.path.lexists(shared))

    def test_shared_links_can_be_turned_off(self):
        m = json.loads(self.mapfile.read_text())
        m["shared_skills"] = False
        self.mapfile.write_text(json.dumps(m))
        (self.repo / "go.mod").write_text("module x\n")
        self.apply()
        self.assertFalse((self.repo / ".agents").exists())

    def test_codex_hook_install_and_uninstall(self):
        self.codex.mkdir()
        (self.codex / "config.toml").write_text("[features]\nhooks = true\n")
        other = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo other"}]}]}}
        (self.codex / "hooks.json").write_text(json.dumps(other))
        r = self.run_cmd("install-hook", "--agent", "codex")
        self.assertIn("approve", r.stdout)
        hooks = json.loads((self.codex / "hooks.json").read_text())["hooks"]["SessionStart"]
        cmd = hooks[-1]["hooks"][0]["command"]
        self.assertIn("hook --agent codex", cmd)
        (self.repo / "go.mod").write_text("module x\n")
        out = subprocess.run(["bash", "-c", cmd], input=json.dumps({"cwd": str(self.repo)}), env=self.env,
                             capture_output=True, text=True)
        self.assertIn("additionalContext", out.stdout)
        self.run_cmd("uninstall-hook", "--agent", "codex")
        self.assertEqual(json.loads((self.codex / "hooks.json").read_text()), other)

    def test_codex_hook_warns_when_hooks_feature_off(self):
        self.codex.mkdir()
        r = self.run_cmd("install-hook", "--agent", "codex")
        self.assertIn("hooks = true", r.stdout)

    def test_codex_hook_scans_even_if_claude_plugin_enabled(self):
        self.cfg.mkdir(parents=True)
        (self.cfg / "settings.json").write_text('{"enabledPlugins": {"auto-skills@auto-skills": true}}')
        (self.repo / "go.mod").write_text("module x\n")
        self.run_cmd("hook", "--agent", "codex", stdin=json.dumps({"cwd": str(self.repo)}))
        self.assertTrue((self.repo / ".agents/skills/golang-patterns").is_symlink())

    def test_pi_extension_install_refuse_foreign_and_uninstall(self):
        ext = self.pi / "extensions/auto-skills.ts"
        r = self.run_cmd("install-hook", "--agent", "pi")
        self.assertTrue(ext.is_file(), r.stdout)
        text = ext.read_text()
        self.assertIn("auto-skills:managed", text)
        self.assertIn(json.dumps(str(SCRIPT)), text)
        self.assertNotIn("__AUTO_SKILLS_SCRIPT__", text)
        self.run_cmd("uninstall-hook", "--agent", "pi")
        self.assertFalse(ext.exists())
        ext.write_text("// someone else's extension\n")
        self.run_cmd("install-hook", "--agent", "pi")
        self.run_cmd("uninstall-hook", "--agent", "pi")
        self.assertEqual(ext.read_text(), "// someone else's extension\n")

    def test_install_all_agents_in_sandbox(self):
        self.codex.mkdir()
        (self.codex / "config.toml").write_text("[features]\nhooks = true\n")
        r = self.run_cmd("install-hook", "--agent", "all")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("auto_skills.py", (self.cfg / "settings.json").read_text())
        self.assertIn("--agent codex", (self.codex / "hooks.json").read_text())
        self.assertTrue((self.pi / "extensions/auto-skills.ts").is_file())


class TestRound4(Base):
    def codex_hooks(self):
        return json.loads((self.codex / "hooks.json").read_text())["hooks"]["SessionStart"]

    def setup_codex(self, starts):
        self.codex.mkdir(exist_ok=True)
        (self.codex / "config.toml").write_text("[features]\nhooks = true\n")
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": starts}}))

    def test_codex_uninstall_keeps_later_hooks_in_place(self):
        self.setup_codex([{"hooks": [{"type": "command", "command": "echo first"}]}])
        self.run_cmd("install-hook", "--agent", "codex")
        starts = self.codex_hooks()
        starts.append({"hooks": [{"type": "command", "command": "echo later"}]})  # trusted after ours
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": starts}}))
        r = self.run_cmd("uninstall-hook", "--agent", "codex")
        self.assertIn("placeholder", r.stdout)
        after = self.codex_hooks()
        self.assertEqual(len(after), 3)
        self.assertEqual(after[2]["hooks"][0]["command"], "echo later")  # same index as before
        self.assertIn("auto-skills:removed", after[1]["hooks"][0]["command"])
        self.run_cmd("install-hook", "--agent", "codex")  # reinstall reuses the slot
        again = self.codex_hooks()
        self.assertEqual(len(again), 3)
        self.assertIn("auto-skills:managed", again[1]["hooks"][0]["command"])

    def test_codex_uninstall_in_mixed_group_keeps_sibling_index(self):
        self.setup_codex([])
        self.run_cmd("install-hook", "--agent", "codex")
        starts = self.codex_hooks()
        starts[0]["hooks"].append({"type": "command", "command": "echo sibling"})
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": starts}}))
        self.run_cmd("uninstall-hook", "--agent", "codex")
        hs = self.codex_hooks()[0]["hooks"]
        self.assertEqual(hs[1]["command"], "echo sibling")

    def test_codex_uninstall_when_last_removes_cleanly(self):
        self.setup_codex([{"hooks": [{"type": "command", "command": "echo first"}]}])
        self.run_cmd("install-hook", "--agent", "codex")
        r = self.run_cmd("uninstall-hook", "--agent", "codex")
        self.assertNotIn("placeholder", r.stdout)
        self.assertEqual(self.codex_hooks(), [{"hooks": [{"type": "command", "command": "echo first"}]}])

    def test_pre_06_state_location_is_still_recognised(self):
        legacy = self.cfg / "auto-skills"
        (self.repo / "go.mod").write_text("module x\n")
        old_env = dict(self.env, AUTO_SKILLS_HOME=str(legacy))   # how 0.5 stored it
        subprocess.run([sys.executable, "-I", str(SCRIPT), "apply", str(self.repo)], env=old_env,
                       capture_output=True, text=True, check=True)
        home = self.tmp / "home"
        home.mkdir()
        new_env = dict(self.env, HOME=str(home))
        new_env.pop("AUTO_SKILLS_HOME")                            # 0.6 default: ~/.agents/auto-skills
        (self.repo / "go.mod").unlink()
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n")
        subprocess.run([sys.executable, "-I", str(SCRIPT), "apply", str(self.repo)], env=new_env,
                       capture_output=True, text=True, check=True)
        self.assertFalse(os.path.lexists(self.repo / ".claude/skills/golang-patterns"))  # still recognised as ours
        self.assertTrue(list((home / ".agents/auto-skills/state").glob("*.json")))       # new writes go to the new home

    def test_pi_extension_uses_session_cwd_and_tells_the_model(self):
        self.run_cmd("install-hook", "--agent", "pi")
        text = (self.pi / "extensions/auto-skills.ts").read_text()
        self.assertIn("ctx?.cwd", text)
        self.assertIn("pi.sendMessage", text)


class TestWorktreeHook(Base):
    def setUp(self):
        super().setUp()
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.commit_go(self.repo)

    def commit_go(self, repo):
        (repo / "go.mod").write_text("module x\n")
        sh("git", "-C", str(repo), "add", "go.mod")
        sh("git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")

    def other_repo(self, path):
        path.mkdir(parents=True)
        sh("git", "-C", str(path), "init", "-q")
        self.commit_go(path)
        return path

    def worktree_hook(self, project_dir=None, stdin="{}"):
        env = dict(self.env, CLAUDE_PROJECT_DIR=str(project_dir)) if project_dir else self.env
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "hook-worktrees"], input=stdin, env=env,
                              capture_output=True, text=True, timeout=60)

    def linked(self, d):
        return (d / ".claude/skills/golang-patterns").is_symlink()

    def test_new_worktree_is_linked_and_stays_clean(self):
        wt = self.tmp / "wt"
        sh("git", "-C", str(self.repo), "worktree", "add", "-q", str(wt))
        r = self.worktree_hook(self.repo)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        for d in (self.repo, wt):
            self.assertTrue(self.linked(d), d)
            self.assertEqual(sh("git", "-C", str(d), "status", "--porcelain").stdout.strip(), "")

    def test_session_cwd_from_stdin_when_no_project_dir(self):
        wt = self.tmp / "wt"
        sh("git", "-C", str(self.repo), "worktree", "add", "-q", str(wt))
        r = self.worktree_hook(stdin=json.dumps({"cwd": str(wt)}))   # started from the linked worktree
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.linked(wt) and self.linked(self.repo))

    def test_stale_registration_reused_by_another_repo_is_left_alone(self):
        wt = self.tmp / "wt"
        sh("git", "-C", str(self.repo), "worktree", "add", "-q", str(wt))
        shutil.rmtree(wt)                                            # registration stays behind
        other = self.other_repo(wt)
        before = self.snapshot(other)
        r = self.worktree_hook(self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.snapshot(other), before)
        self.assertTrue(self.linked(self.repo))

    def test_newline_in_worktree_path_cannot_name_another_repo(self):
        other = self.other_repo(self.tmp / "other")
        before = self.snapshot(other)
        evil = self.tmp / f"evil\nworktree {other}"
        r = sh("git", "-C", str(self.repo), "worktree", "add", "-q", str(evil))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.worktree_hook(self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.snapshot(other), before)
        self.assertTrue(self.linked(evil))                           # the real worktree is still handled

    def test_trailing_space_path_cannot_reach_its_namesake(self):
        other = self.other_repo(self.tmp / "proj")
        before = self.snapshot(other)
        r = sh("git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "spaced", str(self.tmp / "proj "))
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.worktree_hook(self.repo)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.snapshot(other), before)
        self.assertTrue(self.linked(self.repo))

    def test_session_in_trailing_space_repo_stays_in_it(self):
        other = self.other_repo(self.tmp / "proj")
        spaced = self.other_repo(self.tmp / "proj ")
        before = self.snapshot(other)
        r = self.worktree_hook(spaced)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.snapshot(other), before)
        self.assertTrue(self.linked(spaced))

    def test_session_in_repo_named_with_a_line_break_stays_in_it(self):
        # git prints the root followed by a newline; the root is read exactly, not trimmed.
        other = self.other_repo(self.tmp / "proj")
        before = self.snapshot(other)
        for name in ("proj\n", "proj\r", "proj\n\n"):
            odd = self.other_repo(self.tmp / name)
            r = self.worktree_hook(odd)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
            self.assertEqual(self.snapshot(other), before, repr(name))
            self.assertTrue(self.linked(odd), repr(name))

    def test_nested_repo_named_as_a_line_break_cannot_reach_its_parent(self):
        for name in ("\n", "\r", ".\n", "..\n"):
            nested = self.other_repo(self.repo / name)
            r = self.worktree_hook(nested)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
            self.assertFalse(self.linked(self.repo), repr(name))
            self.assertTrue(self.linked(nested), repr(name))

    def test_budget_alarm_is_not_an_oserror(self):
        # git() and the file helpers swallow OSError; the alarm has to get past them.
        src = SCRIPT.read_text()
        self.assertIn("class OverBudget(Exception)", src)
        self.assertNotIn("raise TimeoutError", src)

    def test_outside_a_repository_is_a_quiet_no_op(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        r = self.worktree_hook(plain)
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)

    def test_plugin_runs_it_after_worktree_commands(self):
        hooks = json.loads((SCRIPT.parents[3] / "hooks/hooks.json").read_text())["hooks"]["PostToolUse"]
        entry = [h for g in hooks if g.get("matcher") == "Bash" for h in g["hooks"]]
        self.assertEqual(len(entry), 1)
        self.assertIn("hook-worktrees", entry[0]["command"])
        self.assertEqual(entry[0]["if"], "Bash(*worktree *)")


if __name__ == "__main__":
    unittest.main()
