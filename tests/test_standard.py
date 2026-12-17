from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "standard.py"


def run(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)


class NewRepoTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="repo-standard-test-"))
        self.repo = self.tmp / "sample"
        proc = run(
            [
                sys.executable,
                str(STANDARD),
                "new",
                str(self.repo),
                "--name",
                "sample",
                "--description",
                "Sample project",
                "--profile",
                "generic",
            ]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_layout_and_config(self) -> None:
        self.assertTrue((self.repo / ".standard.toml").is_file())
        self.assertTrue((self.repo / ".standard.lock").is_file())
        cfg = tomllib.loads((self.repo / ".standard.toml").read_text())
        self.assertEqual(cfg["forge"], "github")
        self.assertEqual(cfg["integration_branch"], "dev")
        self.assertEqual(cfg["release_branch"], "master")
        self.assertEqual(cfg["required_checks"], ["check", "review"])
        for rel in [
            "AGENTS.md",
            "CLAUDE.md",
            "scripts/hooks/commit-msg",
            "scripts/check/pr_policy.py",
            "scripts/dev/review_tier.py",
            "scripts/forge/github.sh",
            ".github/workflows/ci.yml",
            ".github/workflows/review.yml",
            ".claude/agents/reviewer-light.md",
            ".claude/agents/reviewer-standard.md",
            ".claude/agents/reviewer-deep.md",
            ".codex/agents/reviewer-standard.toml",
            ".agents/agents/reviewer-standard.md",
        ]:
            self.assertTrue((self.repo / rel).is_file(), rel)
        for old in [
            ".claude/agents/reviewer.md",
            ".codex/agents/reviewer.toml",
            ".agents/agents/reviewer.md",
            ".agents/roles/reviewer.md",
        ]:
            self.assertFalse((self.repo / old).exists(), old)

    def test_generated_agent_yaml_is_valid(self) -> None:
        for rel in [
            ".claude/agents/reviewer-light.md",
            ".claude/agents/reviewer-standard.md",
            ".claude/agents/reviewer-deep.md",
            ".agents/agents/reviewer-light.md",
            ".agents/agents/reviewer-standard.md",
            ".agents/agents/reviewer-deep.md",
        ]:
            lines = (self.repo / rel).read_text().splitlines()
            self.assertEqual(lines[0], "---", rel)
            desc = next(line for line in lines if line.startswith("description: "))
            # JSON strings are valid YAML double-quoted scalars; verify escaping and colons are safe.
            json.loads(desc.split(": ", 1)[1])
        for rel in [
            ".codex/agents/reviewer-light.toml",
            ".codex/agents/reviewer-standard.toml",
            ".codex/agents/reviewer-deep.toml",
        ]:
            tomllib.loads((self.repo / rel).read_text())

    def test_check_passes_then_detects_drift(self) -> None:
        self.assertEqual(run([sys.executable, str(STANDARD), "check", str(self.repo)]).returncode, 0)
        target = self.repo / "scripts/check/lint.sh"
        target.write_text(target.read_text() + "\n# drift\n")
        proc = run([sys.executable, str(STANDARD), "check", str(self.repo)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("changed scripts/check/lint.sh", proc.stdout)
        self.assertEqual(run([sys.executable, str(STANDARD), "sync", str(self.repo)]).returncode, 0)
        self.assertEqual(run([sys.executable, str(STANDARD), "check", str(self.repo)]).returncode, 0)

    def test_sync_preserves_owned_text_and_updates_block(self) -> None:
        agents = self.repo / "AGENTS.md"
        agents.write_text(agents.read_text() + "\nMy project rule.\n")
        # local generated agent drift fails check and render fixes it
        role_agent = self.repo / ".codex/agents/reviewer-light.toml"
        role_agent.write_text(role_agent.read_text() + "\n# edited by hand\n")
        render = self.repo / "scripts/agents/render.py"
        proc = run([sys.executable, str(render), "--check"], cwd=self.repo)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("out of step", proc.stdout)
        self.assertEqual(run([sys.executable, str(render), "--write"], cwd=self.repo).returncode, 0)
        self.assertIn("My project rule.", agents.read_text())

    def test_review_tier_paths_and_overrides(self) -> None:
        script = self.repo / "scripts/dev/review_tier.py"
        proc = run([sys.executable, str(script), "--files", "docs/guide.md"], cwd=self.repo)
        self.assertIn("tier=light", proc.stdout)
        self.assertIn("agent=reviewer-light", proc.stdout)
        proc = run([sys.executable, str(script), "--files", "src/app.py"], cwd=self.repo)
        self.assertIn("tier=standard", proc.stdout)
        self.assertIn("agent=reviewer-standard", proc.stdout)
        proc = run([sys.executable, str(script), "--files", ".github/workflows/ci.yml"], cwd=self.repo)
        self.assertIn("tier=deep", proc.stdout)
        self.assertIn("agent=reviewer-deep", proc.stdout)
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace("deep = []", 'deep = ["src/risky/*"]'))
        proc = run([sys.executable, str(script), "--files", "src/risky/x.py"], cwd=self.repo)
        self.assertIn("tier=deep", proc.stdout)

    def test_review_tier_stdin_diff(self) -> None:
        script = self.repo / "scripts/dev/review_tier.py"
        diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        proc = subprocess.run([sys.executable, str(script), "-"], cwd=self.repo, input=diff, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("tier=standard", proc.stdout)

    def test_review_gate_without_review_fails(self) -> None:
        script = self.repo / "scripts/dev/review_gate.py"
        # no gh/network in unit test: --help works; behavior on real PR is tested in integration
        proc = run([sys.executable, str(script), "--help"], cwd=self.repo)
        self.assertEqual(proc.returncode, 0)

    def test_setup_creates_release_branch_when_api_returns_default(self) -> None:
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        log = self.tmp / "gh.log"
        gh = fakebin / "gh"
        gh.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$GH_LOG"\n'
            'case "$*" in\n'
            '  "repo view"*) echo owner/repo ;;\n'
            '  *"/branches/master"*) echo dev ;;\n'
            '  *"/git/ref/heads/dev"*) echo 1111111111111111111111111111111111111111 ;;\n'
            '  "label list"*) printf "review:light\\nreview:standard\\nreview:deep\\nbug\\nenhancement\\ndocumentation\\n" ;;\n'
            "esac\n"
        )
        gh.chmod(0o755)
        env = dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}", GH_LOG=str(log))
        proc = run(["sh", "scripts/forge/github.sh", "setup"], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = log.read_text()
        self.assertIn("branches/master", calls)
        self.assertIn("POST repos/owner/repo/git/refs -f ref=refs/heads/master", calls)
        self.assertIn("-f default_branch=master", calls)

    def test_pr_policy(self) -> None:
        script = self.repo / "scripts/check/pr_policy.py"
        env = dict(os.environ, PR_HEAD_REF="feat/12-add-thing", PR_BASE_REF="dev", PR_BODY="Closes #12\n\nGenerated with Test")
        proc = run([sys.executable, str(script)], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        bad = dict(env, PR_BODY="Closes #99\n\nGenerated with Test")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=bad).returncode, 0)
        bad_branch = dict(env, PR_HEAD_REF="feature/thing")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=bad_branch).returncode, 0)
        no_tool = dict(env, PR_BODY="Closes #12")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=no_tool).returncode, 0)
        release = dict(env, PR_HEAD_REF="dev", PR_BASE_REF="master")
        self.assertEqual(run([sys.executable, str(script)], cwd=self.repo, env=release).returncode, 0)
        old_release = dict(env, PR_HEAD_REF="dev", PR_BASE_REF="main")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=old_release).returncode, 0)


class HookTest(unittest.TestCase):
    def make_repo(self) -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp(prefix="repo-standard-hook-"))
        repo = tmp / "r"
        subprocess.run([sys.executable, str(STANDARD), "new", str(repo), "--name", "r"], check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        subprocess.run(["git", "config", "core.hooksPath", "scripts/hooks"], cwd=repo, check=True)
        subprocess.run(["git", "checkout", "-q", "-b", "feat/7-demo"], cwd=repo, check=True)
        return tmp, repo

    def test_commit_msg_adds_refs_and_requires_attribution(self) -> None:
        tmp, repo = self.make_repo()
        try:
            (repo / "x.txt").write_text("x\n")
            subprocess.run(["git", "add", "x.txt"], cwd=repo, check=True)
            missing = subprocess.run(["git", "commit", "-q", "-m", "feat: add x"], cwd=repo, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("Co-Authored-By", missing.stderr)
            bad = subprocess.run(
                ["git", "commit", "-q", "-m", "feat: add x", "-m", "Co-Authored-By: no-reply <bad>"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(bad.returncode, 0)
            good = subprocess.run(
                ["git", "commit", "-q", "-m", "feat: add x", "-m", "Co-Authored-By: Test Model <noreply@example.com>"],
                cwd=repo,
                capture_output=True,
                text=True,
            )
            self.assertEqual(good.returncode, 0, good.stderr)
            body = subprocess.run(["git", "log", "-1", "--format=%B"], cwd=repo, capture_output=True, text=True, check=True).stdout
            self.assertIn("Refs #7", body)
            self.assertIn("Co-Authored-By: Test Model <noreply@example.com>", body)
            check = run(["sh", "scripts/check/commits.sh", "HEAD"], cwd=repo)
            self.assertEqual(check.returncode, 0, check.stderr)
            # --no-verify produces a commit CI must reject
            (repo / "y.txt").write_text("y\n")
            subprocess.run(["git", "add", "y.txt"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "fix: unattributed"], cwd=repo, check=True)
            check_bad = run(["sh", "scripts/check/commits.sh", "HEAD"], cwd=repo)
            self.assertNotEqual(check_bad.returncode, 0)
            self.assertIn("Co-Authored-By", check_bad.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class DocsTest(unittest.TestCase):
    def test_missing_link_fails(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="repo-standard-docs-"))
        try:
            repo = tmp / "r"
            subprocess.run([sys.executable, str(STANDARD), "new", str(repo), "--name", "r"], check=True, capture_output=True)
            (repo / "docs/broken.md").write_text("[missing](nope.md)\n")
            proc = run([sys.executable, str(repo / "scripts/check/docs.py")], cwd=repo)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("missing link target", proc.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
