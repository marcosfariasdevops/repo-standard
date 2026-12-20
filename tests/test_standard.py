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


def clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if extra:
        env.update(extra)
    return env


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    use_env = clean_git_env() if env is None else env
    return subprocess.run(cmd, cwd=cwd, env=use_env, capture_output=True, text=True)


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
        self.assertEqual(cfg["agents"], ["claude", "codex"])
        self.assertFalse(cfg["require_attribution"])
        for rel in [
            "AGENTS.md",
            "CLAUDE.md",
            "scripts/hooks/commit-msg",
            "scripts/check/pr_policy.py",
            "scripts/check/review_tier.py",
            "scripts/check/review_gate.py",
            "scripts/lib/config.py",
            "scripts/dev/review.sh",
            "scripts/dev/release.sh",
            "scripts/forge/github.sh",
            ".github/workflows/ci.yml",
            ".github/workflows/review.yml",
            ".claude/agents/reviewer-light.md",
            ".claude/agents/reviewer-standard.md",
            ".claude/agents/reviewer-deep.md",
            ".codex/agents/reviewer-light.toml",
            ".codex/agents/reviewer-standard.toml",
            ".codex/agents/reviewer-deep.toml",
        ]:
            self.assertTrue((self.repo / rel).is_file(), rel)
        for absent in [
            "scripts/dev/review_tier.py",
            "scripts/dev/review_gate.py",
            ".agents/agents/reviewer-light.md",
            ".agents/agents/reviewer-standard.md",
            ".agents/agents/reviewer-deep.md",
            ".agents/rules",
            ".claude/agents/reviewer.md",
            ".codex/agents/reviewer.toml",
        ]:
            self.assertFalse((self.repo / absent).exists(), absent)

    def test_review_workflow_bootstrap_adoption(self) -> None:
        text = (ROOT / "templates/base/.github/workflows/review.yml").read_text()
        self.assertIn("ref: ${{ github.event.pull_request.base.sha }}", text)
        self.assertIn(
            "[ ! -f scripts/check/review_gate.py ] && [ ! -f scripts/dev/review_gate.py ] && [ ! -f .standard.toml ]",
            text,
        )
        self.assertIn("if: steps.detect.outputs.bootstrap == 'true'", text)
        self.assertIn("ref: ${{ github.event.pull_request.head.sha }}", text)
        self.assertIn('python3 -B "$gate" --pr "$PR" --head "$HEAD"', text)

    def test_generated_agent_yaml_and_antigravity_target(self) -> None:
        for rel in [
            ".claude/agents/reviewer-light.md",
            ".claude/agents/reviewer-standard.md",
            ".claude/agents/reviewer-deep.md",
        ]:
            lines = (self.repo / rel).read_text().splitlines()
            self.assertEqual(lines[0], "---", rel)
            desc = next(line for line in lines if line.startswith("description: "))
            json.loads(desc.split(": ", 1)[1])
        for rel in [
            ".codex/agents/reviewer-light.toml",
            ".codex/agents/reviewer-standard.toml",
            ".codex/agents/reviewer-deep.toml",
        ]:
            tomllib.loads((self.repo / rel).read_text())

        # Enable antigravity target and verify templates/ AGENTS.md is skipped while pkg/ AGENTS.md is rendered.
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace('agents = ["claude", "codex"]', 'agents = ["claude", "codex", "antigravity"]'))
        (self.repo / "templates/base").mkdir(parents=True)
        (self.repo / "templates/base/AGENTS.md").write_text("# Template\n")
        (self.repo / "pkg").mkdir()
        (self.repo / "pkg/AGENTS.md").write_text("# Package\n")
        proc = run([sys.executable, str(self.repo / "scripts/agents/render.py"), "--write"], cwd=self.repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.repo / ".agents/agents/reviewer-standard.md").is_file())
        # Front matter must use only what agy 1.6.1 accepts: model is inherit|flash|pro, tools are real tool names.
        expected_models = {"light": "flash", "standard": "inherit", "deep": "pro"}
        for tier, model in expected_models.items():
            lines = (self.repo / f".agents/agents/reviewer-{tier}.md").read_text().splitlines()
            self.assertEqual(lines[0], "---")
            self.assertIn(f"name: reviewer-{tier}", lines)
            self.assertIn(f"model: {model}", lines)
            self.assertIn("tools: [read_file, write_file, run_command, send_message]", lines)
            desc = next(line for line in lines if line.startswith("description: "))
            json.loads(desc.split(": ", 1)[1])
        rule = (self.repo / ".agents/rules/pkg.md").read_text()
        self.assertIn("trigger: glob", rule)
        self.assertIn('globs: "pkg/**"', rule)
        self.assertTrue((self.repo / ".agents/rules/pkg.md").is_file())
        self.assertFalse((self.repo / ".agents/rules/templates-base.md").exists())
        # No MCP config without the delegate server and the gate script.
        self.assertFalse((self.repo / ".agents/mcp_config.json").exists())

    def _antigravity_repo(self, with_server: bool = True) -> list[str]:
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace('agents = ["claude", "codex"]', 'agents = ["claude", "codex", "antigravity"]'))
        if with_server:
            server = self.repo / "skills/delegate/scripts/run_check_mcp.py"
            server.parent.mkdir(parents=True)
            server.write_text("# stub\n")
            gate = self.repo / "scripts/check/gate.sh"
            gate.parent.mkdir(parents=True, exist_ok=True)
            gate.write_text("exit 0\n")
        return [sys.executable, str(self.repo / "scripts/agents/render.py")]

    def test_antigravity_mcp_config_drift(self) -> None:
        render = self._antigravity_repo()
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        path = self.repo / ".agents/mcp_config.json"
        entry = json.loads(path.read_text())["mcpServers"]["run_check"]
        self.assertEqual(entry["command"], "sh")
        self.assertIn("run_check_mcp.py", entry["args"][1])
        self.assertIn("scripts/check/gate.sh", entry["args"][1])
        self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)
        path.write_text(path.read_text().replace("run_check_mcp.py", "other.py"))
        proc = run(render + ["--check"], cwd=self.repo)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("out of step: .agents/mcp_config.json entry run_check", proc.stdout)
        path.unlink()
        self.assertIn("missing .agents/mcp_config.json", run(render + ["--check"], cwd=self.repo).stdout)

    def test_antigravity_mcp_config_keeps_user_servers(self) -> None:
        render = self._antigravity_repo()
        path = self.repo / ".agents/mcp_config.json"
        path.parent.mkdir(exist_ok=True)
        user = {"extra": 1, "mcpServers": {"github": {"command": "gh-mcp", "env": {"TOKEN": "x"}}}}
        path.write_text(json.dumps(user))
        # drift is reported only on our entry, not on the user's other servers
        self.assertIn("entry run_check", run(render + ["--check"], cwd=self.repo).stdout)
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        data = json.loads(path.read_text())
        self.assertEqual(data["extra"], 1)
        self.assertEqual(data["mcpServers"]["github"], user["mcpServers"]["github"])
        self.assertIn("run_check", data["mcpServers"])
        self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)
        # a user edit elsewhere is not drift
        data["mcpServers"]["other"] = {"url": "https://example.com/mcp"}
        path.write_text(json.dumps(data))
        self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)
        # target off: only our key goes
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace(', "antigravity"', ""))
        self.assertIn("entry run_check", run(render + ["--check"], cwd=self.repo).stdout)
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        after = json.loads(path.read_text())
        self.assertEqual(after, {"extra": 1, "mcpServers": {"github": user["mcpServers"]["github"], "other": data["mcpServers"]["other"]}})
        self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)

    def test_antigravity_mcp_config_off_leaves_user_file_and_removes_empty_one(self) -> None:
        render = self._antigravity_repo(with_server=False)
        path = self.repo / ".agents/mcp_config.json"
        path.parent.mkdir(exist_ok=True)
        text = '{"mcpServers": {"github": {"command": "x"}}}'
        path.write_text(text)
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        self.assertEqual(path.read_text(), text)
        self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)
        path.write_text("not json")
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        self.assertEqual(path.read_text(), "not json")
        # a file holding only our entry is removed when the target goes off
        server = self.repo / "skills/delegate/scripts/run_check_mcp.py"
        server.parent.mkdir(parents=True)
        server.write_text("# stub\n")
        gate = self.repo / "scripts/check/gate.sh"
        gate.parent.mkdir(parents=True, exist_ok=True)
        gate.write_text("exit 0\n")
        path.unlink()
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        self.assertTrue(path.is_file())
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace(', "antigravity"', ""))
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        self.assertFalse(path.exists())

    def test_antigravity_off_check_ignores_unparseable_mcp_config(self) -> None:
        render = self._antigravity_repo(with_server=False)
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace(', "antigravity"', ""))
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        path = self.repo / ".agents/mcp_config.json"
        path.parent.mkdir(exist_ok=True)
        for content in (b"not json", b'{"mcpServers": null}', b"[]", b"\xff\xfe"):
            path.write_bytes(content)
            proc = run(render + ["--check"], cwd=self.repo)
            self.assertEqual(proc.returncode, 0, proc.stdout)
            self.assertNotIn("mcp_config", proc.stdout)
            self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
            self.assertEqual(path.read_bytes(), content)
        # with the target on and the server shipped, our entry cannot be managed in such a file: still reported
        server = self.repo / "skills/delegate/scripts/run_check_mcp.py"
        server.parent.mkdir(parents=True)
        server.write_text("# stub\n")
        gate = self.repo / "scripts/check/gate.sh"
        gate.parent.mkdir(parents=True, exist_ok=True)
        gate.write_text("exit 0\n")
        cfg.write_text(cfg.read_text().replace('"codex"]', '"codex", "antigravity"]'))
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        path.write_text("not json")
        proc = run(render + ["--check"], cwd=self.repo)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("is not valid JSON", proc.stdout)

    def test_antigravity_write_without_change_keeps_mcp_file_untouched(self) -> None:
        render = self._antigravity_repo()
        path = self.repo / ".agents/mcp_config.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"café": {"command": "gh-mcp", "args": ["né"]}}}), encoding="utf-8")
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        text = path.read_text(encoding="utf-8")
        self.assertIn("café", text)
        self.assertNotIn(chr(92) + "u00e9", text)
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        before = path.stat()
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        after = path.stat()
        self.assertEqual(path.read_text(encoding="utf-8"), text)
        self.assertEqual((after.st_mtime_ns, after.st_ino), (before.st_mtime_ns, before.st_ino))

    def test_antigravity_write_keeps_in_step_file_in_any_formatting(self) -> None:
        render = self._antigravity_repo()
        path = self.repo / ".agents/mcp_config.json"
        path.parent.mkdir(exist_ok=True)
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        data = json.loads(path.read_text())
        data["mcpServers"]["github"] = {"command": "gh-mcp"}
        path.write_text(json.dumps(data, indent=4) + "\n")
        os.utime(path, ns=(1_000_000_000, 1_000_000_000))
        before, content = path.stat(), path.read_bytes()
        self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        after = path.stat()
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual((after.st_mtime_ns, after.st_ino), (before.st_mtime_ns, before.st_ino))

    def test_antigravity_write_adds_entry_to_object_without_mcp_servers(self) -> None:
        render = self._antigravity_repo()
        path = self.repo / ".agents/mcp_config.json"
        path.parent.mkdir(exist_ok=True)
        for start in ({}, {"other": 1}):
            path.write_text(json.dumps(start) + "\n")
            checked = run(render + ["--check"], cwd=self.repo)
            self.assertNotEqual(checked.returncode, 0)
            self.assertIn("out of step: .agents/mcp_config.json entry run_check", checked.stdout)
            proc = run(render + ["--write"], cwd=self.repo)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(path.read_text())
            self.assertIn("run_check", data["mcpServers"])
            self.assertEqual({k: v for k, v in data.items() if k != "mcpServers"}, start)
            self.assertEqual(run(render + ["--check"], cwd=self.repo).returncode, 0)

    def test_generated_antigravity_agents_leave_command_execution_policy_unset(self) -> None:
        render = self._antigravity_repo(with_server=False)
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        agents = sorted((self.repo / ".agents/agents").glob("*.md"))
        self.assertTrue(agents)
        for path in agents:
            text = path.read_text()
            self.assertNotIn("commandExecutionPolicy", text, path.name)
            self.assertIn("cannot reach the network", text, path.name)
            self.assertIn("not verified", text, path.name)

    def test_antigravity_command_execution_policy_is_opt_in_and_validated(self) -> None:
        render = self._antigravity_repo(with_server=False)
        cfg = self.repo / ".standard.toml"
        base = cfg.read_text()
        cfg.write_text(base + '\n[agent_adapters.antigravity.deep]\ncommand_execution_policy = "eager"\n')
        self.assertEqual(run(render + ["--write"], cwd=self.repo).returncode, 0)
        self.assertIn("commandExecutionPolicy: eager", (self.repo / ".agents/agents/reviewer-deep.md").read_text())
        self.assertNotIn("commandExecutionPolicy", (self.repo / ".agents/agents/reviewer-light.md").read_text())
        cfg.write_text(base + '\n[agent_adapters.antigravity.deep]\ncommand_execution_policy = "unrestricted"\n')
        proc = run(render + ["--write"], cwd=self.repo)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("command_execution_policy", proc.stderr)

    def test_check_passes_then_detects_drift(self) -> None:
        self.assertEqual(run([sys.executable, str(STANDARD), "check", str(self.repo)]).returncode, 0)
        target = self.repo / "scripts/check/lint.sh"
        target.write_text(target.read_text() + "\n# drift\n")
        proc = run([sys.executable, str(STANDARD), "check", str(self.repo)])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("changed scripts/check/lint.sh", proc.stdout)
        self.assertEqual(run([sys.executable, str(STANDARD), "sync", str(self.repo)]).returncode, 0)
        self.assertEqual(run([sys.executable, str(STANDARD), "check", str(self.repo)]).returncode, 0)

    def test_check_validates_agent_scopes(self) -> None:
        script = self.repo / "scripts/check/standard.py"

        def check() -> subprocess.CompletedProcess:
            return run([sys.executable, str(script)], cwd=self.repo)

        absent = check()
        self.assertEqual(absent.returncode, 0, absent.stdout + absent.stderr)

        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src/app.py").write_text("x = 1\n")
        (self.repo / "docs").mkdir(exist_ok=True)
        (self.repo / "docs/guide.md").write_text("# Guide\n")
        scopes = self.repo / ".agent-scopes.toml"
        scopes.write_text('[scope.app]\nwrite = ["src"]\nread = ["docs"]\ncheck = "echo ok"\n')
        valid = check()
        self.assertEqual(valid.returncode, 0, valid.stdout + valid.stderr)

        cases = [
            ("bad TOML", "[scope.app\nwrite = [", "invalid TOML"),
            ("unknown key", '[scope.app]\nwrite = ["src"]\nfoo = 1\n', "unknown keys"),
            ("wrong type", '[scope.app]\nwrite = "src"\n', "write must be a list"),
            ("missing path", '[scope.app]\nwrite = ["missing"]\n', "does not exist"),
            ("absolute path", '[scope.app]\nwrite = ["/etc/passwd"]\n', "must be repository-relative"),
            ("traversal", '[scope.app]\nwrite = ["src/../docs"]\n', "must not contain '..'"),
            ("protected", '[scope.app]\nwrite = [".git/config"]\n', "targets protected path"),
            ("duplicate", '[scope.app]\nwrite = ["src", "./src/"]\n', "duplicate write path"),
            ("overlap", '[scope.app]\nwrite = ["src"]\nread = ["src/app.py"]\n', "already covered by write"),
        ]
        for _label, text, needle in cases:
            scopes.write_text(text)
            proc = check()
            self.assertNotEqual(proc.returncode, 0, (_label, proc.stdout, proc.stderr))
            self.assertIn(needle, proc.stdout + proc.stderr, _label)

    def test_sync_preserves_owned_text_and_whole_files(self) -> None:
        agents = self.repo / "AGENTS.md"
        agents.write_text(agents.read_text() + "\nMy project rule.\n")
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace("own = []", 'own = ["CLAUDE.md"]'))
        claude = self.repo / "CLAUDE.md"
        claude.write_text("# Custom CLAUDE\n")

        role_agent = self.repo / ".codex/agents/reviewer-light.toml"
        role_agent.write_text(role_agent.read_text() + "\n# edited by hand\n")
        render = self.repo / "scripts/agents/render.py"
        proc = run([sys.executable, str(render), "--check"], cwd=self.repo)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("out of step", proc.stdout)
        self.assertEqual(run([sys.executable, str(STANDARD), "sync", str(self.repo)]).returncode, 0)
        self.assertEqual(run([sys.executable, str(STANDARD), "check", str(self.repo)]).returncode, 0)
        self.assertIn("My project rule.", agents.read_text())
        self.assertEqual(claude.read_text(), "# Custom CLAUDE\n")

    def test_review_tier_paths_and_overrides(self) -> None:
        script = self.repo / "scripts/check/review_tier.py"
        proc = run([sys.executable, str(script), "--files", "docs/guide.md"], cwd=self.repo)
        self.assertIn("tier=light", proc.stdout)
        self.assertIn("agent=reviewer-light", proc.stdout)
        proc = run([sys.executable, str(script), "--files", "docs/coauthor.md"], cwd=self.repo)
        self.assertIn("tier=light", proc.stdout)
        proc = run([sys.executable, str(script), "--files", ".agent-delegate/ledger.jsonl"], cwd=self.repo)
        self.assertIn("tier=light", proc.stdout)
        proc = run([sys.executable, str(script), "--files", ".agent-delegate/handoffs/abc.md"], cwd=self.repo)
        self.assertIn("tier=light", proc.stdout)
        proc = run([sys.executable, str(script), "--files", "src/auth/token.py"], cwd=self.repo)
        self.assertIn("tier=deep", proc.stdout)
        proc = run([sys.executable, str(script), "--files", "scripts/lib/config.py"], cwd=self.repo)
        self.assertIn("tier=deep", proc.stdout)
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
        script = self.repo / "scripts/check/review_tier.py"
        diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        proc = subprocess.run(
            [sys.executable, str(script), "-"],
            cwd=self.repo,
            env=clean_git_env(),
            input=diff,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("tier=standard", proc.stdout)

    def test_review_tier_and_gate_delta_and_collaborator(self) -> None:
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        log = self.tmp / "gh.log"
        pr_json = self.tmp / "pr.json"
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "open(os.environ['GH_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    print(open(os.environ['PR_JSON']).read())\n"
            "elif args[:1] == ['api'] and '/pulls/' in args[1] and args[1].endswith('/files'):\n"
            "    print('scripts/check/lint.sh')\n"
            "elif args[:1] == ['api'] and '/compare/' in args[1]:\n"
            "    print('docs/guide.md')\n"
        )
        gh.chmod(0o755)
        env = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "GH_LOG": str(log), "PR_JSON": str(pr_json)})

        # 1) After approve, delta narrows both review= and agent=, and replaces stale review:* label.
        pr_json.write_text(
            json.dumps(
                {
                    "baseRefName": "dev",
                    "headRefOid": "bbbbbbb000000000000000000000000000000000",
                    "author": {"login": "alice"},
                    "labels": [{"name": "review:light"}],
                    "reviews": [
                        {
                            "author": {"login": "alice"},
                            "authorAssociation": "OWNER",
                            "body": "Verdict: approve, reviewed by M, round 1, risk low, tier deep, commit aaaaaaa",
                        }
                    ],
                }
            )
        )
        proc = run([sys.executable, "scripts/check/review_tier.py", "--pr", "10"], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("tier=deep", proc.stdout)
        self.assertIn("review=light", proc.stdout)
        self.assertIn("agent=reviewer-light", proc.stdout)
        self.assertIn("since=aaaaaaa", proc.stdout)
        calls = log.read_text()
        self.assertIn("--remove-label review:light --add-label review:deep", calls)

        # 2) After request changes, round is NOT downgraded to light.
        pr_json.write_text(
            json.dumps(
                {
                    "baseRefName": "dev",
                    "headRefOid": "bbbbbbb000000000000000000000000000000000",
                    "author": {"login": "alice"},
                    "labels": [{"name": "review:deep"}],
                    "reviews": [
                        {
                            "author": {"login": "alice"},
                            "authorAssociation": "OWNER",
                            "body": "Verdict: request changes, reviewed by M, round 1, risk high, tier deep, commit aaaaaaa",
                        }
                    ],
                }
            )
        )
        proc = run([sys.executable, "scripts/check/review_tier.py", "--pr", "10", "--no-label"], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("review=deep", proc.stdout)
        self.assertIn("agent=reviewer-deep", proc.stdout)

        # 3) Collaborator review satisfies review_gate.py.
        pr_json.write_text(
            json.dumps(
                {
                    "baseRefName": "dev",
                    "headRefOid": "bbbbbbb000000000000000000000000000000000",
                    "author": {"login": "alice"},
                    "labels": [{"name": "review:deep"}],
                    "reviews": [
                        {
                            "author": {"login": "bob"},
                            "authorAssociation": "COLLABORATOR",
                            "body": "Verdict: approve, reviewed by M, round 1, risk low, tier deep, commit bbbbbbb",
                        }
                    ],
                }
            )
        )
        gate = run([sys.executable, "scripts/check/review_gate.py", "--pr", "10"], cwd=self.repo, env=env)
        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
        self.assertIn("approved at deep", gate.stdout)

    def test_setup_and_audit_honor_standard_toml(self) -> None:
        cfg = self.repo / ".standard.toml"
        cfg.write_text(
            cfg.read_text()
            .replace('merge_method = "merge"', 'merge_method = "squash"')
            .replace("auto_merge = true", "auto_merge = false")
            .replace('required_checks = ["check", "review"]', 'required_checks = ["check", "review", "custom"]')
        )
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        log = self.tmp / "gh.log"
        payload_dir = self.tmp / "rulesets"
        payload_dir.mkdir()
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "open(os.environ['GH_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "store = pathlib.Path(os.environ['PAYLOAD_DIR'])\n"
            "ids = {'repo-standard': '1', 'repo-standard-milestones': '2'}\n"
            "if '--input' in args:\n"
            "    idx = args.index('--input')\n"
            "    data = json.loads(open(args[idx + 1]).read())\n"
            "    (store / f\"{ids[data['name']]}.json\").write_text(json.dumps(data))\n"
            "if args[:2] == ['repo', 'view']:\n"
            "    print('owner/repo')\n"
            "elif args[:2] == ['label', 'list']:\n"
            "    for lbl in ['review:light', 'review:standard', 'review:deep', 'bug', 'enhancement', 'documentation']:\n"
            "        print(lbl)\n"
            "elif args[:1] == ['api']:\n"
            "    path = next(a for a in args[1:] if a.startswith('repos/'))\n"
            "    if path == 'repos/owner/repo' and 'PATCH' not in args:\n"
            "        print(json.dumps({\n"
            "            'allow_auto_merge': False,\n"
            "            'delete_branch_on_merge': True,\n"
            "            'allow_merge_commit': False,\n"
            "            'allow_squash_merge': True,\n"
            "            'allow_rebase_merge': False,\n"
            "            'default_branch': 'master',\n"
            "        }))\n"
            "    elif path.endswith('/branches/master'):\n"
            "        print('dev')\n"
            "    elif path.endswith('/git/ref/heads/dev'):\n"
            "        print('1111111111111111111111111111111111111111')\n"
            "    elif path.endswith('/rulesets') and 'POST' not in args:\n"
            "        jq = args[args.index('--jq') + 1] if '--jq' in args else ''\n"
            "        for name, rid in ids.items():\n"
            "            if f'\"{name}\"' in jq and (store / f'{rid}.json').exists():\n"
            "                print(rid)\n"
            "    elif '/rulesets/' in path and 'PUT' not in args:\n"
            "        rid = path.rsplit('/', 1)[1]\n"
            "        print((store / f'{rid}.json').read_text())\n"
        )
        gh.chmod(0o755)
        env = clean_git_env(
            {"PATH": f"{fakebin}:{os.environ['PATH']}", "GH_LOG": str(log), "PAYLOAD_DIR": str(payload_dir)}
        )
        proc = run(["sh", "scripts/forge/github.sh", "setup"], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = log.read_text()
        self.assertIn("allow_auto_merge=false", calls)
        self.assertIn("allow_squash_merge=true", calls)
        self.assertIn("allow_merge_commit=false", calls)
        self.assertIn("POST repos/owner/repo/git/refs -f ref=refs/heads/master", calls)
        self.assertIn("-f default_branch=master", calls)
        main_rs = json.loads((payload_dir / "1.json").read_text())
        self.assertEqual(main_rs["conditions"]["ref_name"]["include"], ["refs/heads/dev", "refs/heads/master"])
        self.assertIn("deletion", [r["type"] for r in main_rs["rules"]])
        checks = next(r for r in main_rs["rules"] if r["type"] == "required_status_checks")
        self.assertEqual([c["context"] for c in checks["parameters"]["required_status_checks"]], ["check", "review", "custom"])
        ms_rs = json.loads((payload_dir / "2.json").read_text())
        self.assertEqual(ms_rs["conditions"]["ref_name"]["include"], ["refs/heads/milestone/*"])
        ms_rule_types = [r["type"] for r in ms_rs["rules"]]
        self.assertNotIn("deletion", ms_rule_types)
        self.assertIn("pull_request", ms_rule_types)
        self.assertIn("non_fast_forward", ms_rule_types)
        audit = run(["sh", "scripts/forge/github.sh", "audit"], cwd=self.repo, env=env)
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)

    def test_docs_skips_inline_code_and_fenced_blocks(self) -> None:
        (self.repo / ".astro").mkdir()
        (self.repo / ".astro/ignored.md").write_text("[ignored](missing-astro.md)\n")
        (self.repo / "docs/code.md").write_text(
            "Use `[text](missing-inline.md)` and ``![alt](missing-inline-image.md)``.\n\n"
            "``foo ```bar`` and `baz`.\n\n"
            "```markdown\n[fenced](missing-fenced.md)\n```\n\n"
            "~~~\n[tilde](missing-tilde.md)\n~~~\n"
        )
        ok = run([sys.executable, str(self.repo / "scripts/check/docs.py")], cwd=self.repo)
        self.assertEqual(ok.returncode, 0, ok.stdout)
        (self.repo / "docs/broken.md").write_text("``foo ```bar`` and [real](missing-real.md) and `baz`.\n")
        broken = run([sys.executable, str(self.repo / "scripts/check/docs.py")], cwd=self.repo)
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn("missing link target: missing-real.md", broken.stdout)

    def test_lint_ignores_node_modules_python(self) -> None:
        bad = self.repo / "node_modules/pkg/bad.py"
        bad.parent.mkdir(parents=True)
        bad.write_text("def broken(:\n")
        proc = run(["sh", "scripts/check/lint.sh"], cwd=self.repo)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_github_setup_and_audit_without_rulesets(self) -> None:
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace("auto_merge = true", "auto_merge = false\nrulesets = false"))
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        log = self.tmp / "gh.log"
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "open(os.environ['GH_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "if args[:2] == ['repo', 'view']:\n"
            "    print('owner/repo')\n"
            "elif args[:2] == ['label', 'list']:\n"
            "    for lbl in ['review:light', 'review:standard', 'review:deep', 'bug', 'enhancement', 'documentation']:\n"
            "        print(lbl)\n"
            "elif args[:1] == ['api']:\n"
            "    path = next(a for a in args[1:] if a.startswith('repos/'))\n"
            "    if '/rulesets' in path:\n"
            "        print('unexpected rulesets call', file=sys.stderr)\n"
            "        sys.exit(1)\n"
            "    if path == 'repos/owner/repo' and 'PATCH' not in args:\n"
            "        print(json.dumps({\n"
            "            'allow_auto_merge': False,\n"
            "            'delete_branch_on_merge': True,\n"
            "            'allow_merge_commit': True,\n"
            "            'allow_squash_merge': False,\n"
            "            'allow_rebase_merge': False,\n"
            "            'default_branch': 'master',\n"
            "        }))\n"
            "    elif path.endswith('/branches/master'):\n"
            "        print('master')\n"
            "    elif path.endswith('/git/ref/heads/dev'):\n"
            "        print('1' * 40)\n"
        )
        gh.chmod(0o755)
        env = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "GH_LOG": str(log)})
        setup = run(["sh", "scripts/forge/github.sh", "setup"], cwd=self.repo, env=env)
        self.assertEqual(setup.returncode, 0, setup.stdout + setup.stderr)
        self.assertIn("skipping rulesets (rulesets = false in .standard.toml)", setup.stdout)
        audit = run(["sh", "scripts/forge/github.sh", "audit"], cwd=self.repo, env=env)
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
        self.assertIn("skipping rulesets audit (rulesets = false in .standard.toml)", audit.stdout)
        self.assertNotIn("/rulesets", log.read_text())

    def test_github_rulesets_403_prints_hint(self) -> None:
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['repo', 'view']:\n"
            "    print('owner/repo')\n"
            "elif args[:2] == ['label', 'list']:\n"
            "    for lbl in ['review:light', 'review:standard', 'review:deep', 'bug', 'enhancement', 'documentation']:\n"
            "        print(lbl)\n"
            "elif args[:1] == ['api']:\n"
            "    path = next(a for a in args[1:] if a.startswith('repos/'))\n"
            "    if path.endswith('/rulesets'):\n"
            "        print('gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)', file=sys.stderr)\n"
            "        sys.exit(1)\n"
            "    if path == 'repos/owner/repo':\n"
            "        print(json.dumps({\n"
            "            'allow_auto_merge': True,\n"
            "            'delete_branch_on_merge': True,\n"
            "            'allow_merge_commit': True,\n"
            "            'allow_squash_merge': False,\n"
            "            'allow_rebase_merge': False,\n"
            "            'default_branch': 'master',\n"
            "        }))\n"
        )
        gh.chmod(0o755)
        env = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}"})
        audit = run(["sh", "scripts/forge/github.sh", "audit"], cwd=self.repo, env=env)
        self.assertNotEqual(audit.returncode, 0)
        self.assertIn("set rulesets = false in .standard.toml", audit.stderr)

    def test_finish_respects_auto_merge_false(self) -> None:
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace("auto_merge = true", "auto_merge = false"))
        run(["git", "config", "user.email", "t@example.com"], cwd=self.repo)
        run(["git", "config", "user.name", "Test"], cwd=self.repo)
        run(["git", "add", "."], cwd=self.repo)
        commit = run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)
        self.assertEqual(commit.returncode, 0, commit.stderr)
        head = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()
        origin = self.tmp / "origin.git"
        run(["git", "init", "-q", "--bare", str(origin)])
        run(["git", "remote", "add", "origin", str(origin)], cwd=self.repo)
        push = run(["git", "push", "-q", "origin", "dev"], cwd=self.repo)
        self.assertEqual(push.returncode, 0, push.stderr)
        run(["git", "fetch", "-q", "origin"], cwd=self.repo)

        pr_json = self.tmp / "pr.json"
        runs_json = self.tmp / "runs.json"
        status_json = self.tmp / "status.json"
        state_file = self.tmp / "state.txt"
        log = self.tmp / "gh.log"
        pr_json.write_text(
            json.dumps(
                {
                    "number": 12,
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "dev",
                    "headRefName": "feat/12-pending-direct-merge",
                    "headRefOid": head,
                    "mergeStateStatus": "CLEAN",
                    "closingIssuesReferences": [],
                    "statusCheckRollup": [],
                    "author": {"login": "alice"},
                    "reviews": [
                        {
                            "author": {"login": "bob"},
                            "authorAssociation": "COLLABORATOR",
                            "body": f"Verdict: approve, reviewed by M, round 1, risk low, tier light, commit {head}",
                        }
                    ],
                    "labels": [],
                }
            )
        )
        status_json.write_text(json.dumps({"state": "pending", "total_count": 0, "statuses": []}))
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "open(os.environ['GH_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    data = json.load(open(os.environ['PR_JSON']))\n"
            "    data['state'] = open(os.environ['STATE_FILE']).read().strip()\n"
            "    print(json.dumps(data))\n"
            "elif args[:2] == ['pr', 'merge']:\n"
            "    open(os.environ['STATE_FILE'], 'w').write('MERGED\\n')\n"
            "elif args[:1] == ['api']:\n"
            "    path = next(a for a in args[1:] if a.startswith('repos/'))\n"
            "    if '/check-runs' in path:\n"
            "        print(open(os.environ['RUNS_JSON']).read())\n"
            "    elif path.endswith('/status'):\n"
            "        print(open(os.environ['STATUS_JSON']).read())\n"
            "    elif path.endswith('/files'):\n"
            "        print('docs/guide.md')\n"
            "    elif '/compare/' in path:\n"
            "        print('docs/guide.md')\n"
        )
        gh.chmod(0o755)
        env = clean_git_env(
            {
                "PATH": f"{fakebin}:{os.environ['PATH']}",
                "GH_LOG": str(log),
                "PR_JSON": str(pr_json),
                "RUNS_JSON": str(runs_json),
                "STATUS_JSON": str(status_json),
                "STATE_FILE": str(state_file),
            }
        )

        state_file.write_text("OPEN\n")
        runs_json.write_text(
            json.dumps({"check_runs": [{"id": 1, "name": "check", "status": "in_progress", "conclusion": None}]})
        )
        pending = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertNotEqual(pending.returncode, 0)
        self.assertIn("checks still pending for #12", pending.stderr)
        self.assertNotIn("pr merge", log.read_text())

        state_file.write_text("OPEN\n")
        runs_json.write_text(
            json.dumps({"check_runs": [{"id": 1, "name": "check", "status": "completed", "conclusion": "success"}]})
        )
        merged = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertIn("finish.sh: merged #12", merged.stdout)
        calls = log.read_text()
        self.assertIn(f"pr merge 12 --merge --match-head-commit {head}", calls)
        self.assertNotIn("--auto", calls)

    def make_finish_fixture(
        self, auto_merge: str
    ) -> tuple[dict[str, str], str, Path, Path, Path, Path]:
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace("auto_merge = true", f"auto_merge = {auto_merge}"))
        run(["git", "config", "user.email", "t@example.com"], cwd=self.repo)
        run(["git", "config", "user.name", "Test"], cwd=self.repo)
        run(["git", "add", "."], cwd=self.repo)
        commit = run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)
        self.assertEqual(commit.returncode, 0, commit.stderr)
        head = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()
        origin = self.tmp / "origin.git"
        run(["git", "init", "-q", "--bare", str(origin)])
        run(["git", "remote", "add", "origin", str(origin)], cwd=self.repo)
        push = run(["git", "push", "-q", "origin", "dev"], cwd=self.repo)
        self.assertEqual(push.returncode, 0, push.stderr)
        run(["git", "fetch", "-q", "origin"], cwd=self.repo)

        pr_json = self.tmp / "pr.json"
        runs_json = self.tmp / "runs.json"
        status_json = self.tmp / "status.json"
        state_file = self.tmp / "state.txt"
        log = self.tmp / "gh.log"
        pr_json.write_text(
            json.dumps(
                {
                    "number": 12,
                    "state": "OPEN",
                    "isDraft": False,
                    "baseRefName": "dev",
                    "headRefName": "feat/12-pending-direct-merge",
                    "headRefOid": head,
                    "mergeStateStatus": "CLEAN",
                    "closingIssuesReferences": [],
                    "statusCheckRollup": [],
                    "author": {"login": "alice"},
                    "reviews": [
                        {
                            "author": {"login": "bob"},
                            "authorAssociation": "COLLABORATOR",
                            "body": f"Verdict: approve, reviewed by M, round 1, risk low, tier light, commit {head}",
                        }
                    ],
                    "labels": [],
                }
            )
        )
        status_json.write_text(json.dumps({"state": "pending", "total_count": 0, "statuses": []}))
        state_file.write_text("OPEN\n")
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "open(os.environ['GH_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    data = json.load(open(os.environ['PR_JSON']))\n"
            "    data['state'] = open(os.environ['STATE_FILE']).read().strip()\n"
            "    print(json.dumps(data))\n"
            "elif args[:2] == ['pr', 'merge']:\n"
            "    open(os.environ['STATE_FILE'], 'w').write('MERGED\\n')\n"
            "elif args[:1] == ['api']:\n"
            "    path = next(a for a in args[1:] if a.startswith('repos/'))\n"
            "    if '/check-runs' in path:\n"
            "        print(open(os.environ['RUNS_JSON']).read())\n"
            "    elif path.endswith('/status'):\n"
            "        print(open(os.environ['STATUS_JSON']).read())\n"
            "    elif path.endswith('/files'):\n"
            "        print('docs/guide.md')\n"
            "    elif '/compare/' in path:\n"
            "        print('docs/guide.md')\n"
        )
        gh.chmod(0o755)
        env = clean_git_env(
            {
                "PATH": f"{fakebin}:{os.environ['PATH']}",
                "GH_LOG": str(log),
                "PR_JSON": str(pr_json),
                "RUNS_JSON": str(runs_json),
                "STATUS_JSON": str(status_json),
                "STATE_FILE": str(state_file),
            }
        )
        return env, head, runs_json, status_json, state_file, log

    def test_finish_ignores_stale_review_gate_and_review_status_failures(self) -> None:
        env, _head, runs_json, status_json, state_file, log = self.make_finish_fixture("false")
        runs_json.write_text(
            json.dumps(
                {
                    "check_runs": [
                        {"id": 1, "name": "check", "status": "completed", "conclusion": "success"},
                        {"id": 2, "name": "review-gate", "status": "completed", "conclusion": "failure"},
                    ]
                }
            )
        )
        status_json.write_text(
            json.dumps(
                {
                    "state": "failure",
                    "total_count": 1,
                    "statuses": [{"context": "review", "state": "failure"}],
                }
            )
        )
        state_file.write_text("OPEN\n")
        proc = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("finish.sh: merged #12", proc.stdout)
        self.assertIn("pr merge 12", log.read_text())

    def test_finish_still_fails_real_check_and_status_failures(self) -> None:
        env, _head, runs_json, status_json, state_file, log = self.make_finish_fixture("false")
        status_json.write_text(json.dumps({"state": "success", "total_count": 0, "statuses": []}))
        runs_json.write_text(
            json.dumps(
                {
                    "check_runs": [
                        {"id": 1, "name": "check", "status": "completed", "conclusion": "failure"}
                    ]
                }
            )
        )
        state_file.write_text("OPEN\n")
        failed = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("a check of #12 failed", failed.stderr)

        runs_json.write_text(
            json.dumps(
                {
                    "check_runs": [
                        {"id": 1, "name": "check", "status": "completed", "conclusion": "success"}
                    ]
                }
            )
        )
        status_json.write_text(
            json.dumps(
                {
                    "state": "failure",
                    "total_count": 1,
                    "statuses": [{"context": "ci/external", "state": "failure"}],
                }
            )
        )
        state_file.write_text("OPEN\n")
        failed = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("a check of #12 failed", failed.stderr)

        status_json.write_text(json.dumps({"state": "failure", "total_count": 1, "statuses": []}))
        state_file.write_text("OPEN\n")
        failed = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("a check of #12 failed", failed.stderr)

        status_json.write_text(
            json.dumps({"state": "pending", "total_count": 1, "statuses": [{"context": "review", "state": "pending"}]})
        )
        runs_json.write_text(
            json.dumps({"check_runs": [{"id": 1, "name": "check", "status": "in_progress", "conclusion": None}]})
        )
        state_file.write_text("OPEN\n")
        pending = run(["sh", "scripts/dev/finish.sh", "12"], cwd=self.repo, env=env)
        self.assertNotEqual(pending.returncode, 0)
        self.assertIn("checks still pending for #12", pending.stderr)
        self.assertNotIn("pr merge", log.read_text())

    def test_finish_wait_ignores_stale_review_gate_and_review_status_failures(self) -> None:
        env, _head, runs_json, status_json, state_file, log = self.make_finish_fixture("true")
        env["FINISH_INTERVAL"] = "0"
        runs_json.write_text(
            json.dumps(
                {
                    "check_runs": [
                        {"id": 1, "name": "check", "status": "completed", "conclusion": "success"},
                        {"id": 2, "name": "review-gate", "status": "completed", "conclusion": "failure"},
                    ]
                }
            )
        )
        status_json.write_text(
            json.dumps(
                {
                    "state": "failure",
                    "total_count": 1,
                    "statuses": [{"context": "review", "state": "failure"}],
                }
            )
        )
        state_file.write_text("OPEN\n")
        proc = run(["sh", "scripts/dev/finish.sh", "12", "--wait"], cwd=self.repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("auto-merge queued for #12", proc.stdout)
        self.assertIn("pr merge 12 --auto", log.read_text())

    def test_pr_policy_and_require_attribution(self) -> None:
        script = self.repo / "scripts/check/pr_policy.py"
        env = clean_git_env(
            {"PR_HEAD_REF": "feat/12-add-thing", "PR_BASE_REF": "dev", "PR_BODY": "Closes #12"}
        )
        # Default require_attribution = false allows human PR without tool line.
        self.assertEqual(run([sys.executable, str(script)], cwd=self.repo, env=env).returncode, 0)
        bad = dict(env, PR_BODY="Closes #99\n\nGenerated with Test")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=bad).returncode, 0)
        bad_branch = dict(env, PR_HEAD_REF="feature/thing")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=bad_branch).returncode, 0)
        release = dict(env, PR_HEAD_REF="dev", PR_BASE_REF="master")
        self.assertEqual(run([sys.executable, str(script)], cwd=self.repo, env=release).returncode, 0)
        old_release = dict(env, PR_HEAD_REF="dev", PR_BASE_REF="main")
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=old_release).returncode, 0)

        # require_attribution = true enforces trailing tool line.
        cfg = self.repo / ".standard.toml"
        cfg.write_text(cfg.read_text().replace("require_attribution = false", "require_attribution = true"))
        self.assertNotEqual(run([sys.executable, str(script)], cwd=self.repo, env=env).returncode, 0)
        with_tool = dict(env, PR_BODY="Closes #12\n\nGenerated with Test")
        self.assertEqual(run([sys.executable, str(script)], cwd=self.repo, env=with_tool).returncode, 0)

    def test_python_calls_leave_no_pycache(self) -> None:
        check_cache = self.repo / "scripts/check/__pycache__"
        lib_cache = self.repo / "scripts/lib/__pycache__"
        policy_env = clean_git_env(
            {"PR_HEAD_REF": "feat/12-add-thing", "PR_BASE_REF": "dev", "PR_BODY": "Closes #12"}
        )
        policy = run([sys.executable, "scripts/check/pr_policy.py"], cwd=self.repo, env=policy_env)
        self.assertEqual(policy.returncode, 0, policy.stderr)
        self.assertFalse(check_cache.exists())
        self.assertFalse(lib_cache.exists())

        run(["git", "config", "user.email", "t@example.com"], cwd=self.repo)
        run(["git", "config", "user.name", "Test"], cwd=self.repo)
        run(["git", "add", "."], cwd=self.repo)
        commit = run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)
        self.assertEqual(commit.returncode, 0, commit.stderr)
        head = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()

        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    if '--jq' in args:\n"
            "        print(os.environ['FAKE_HEAD'])\n"
            "    else:\n"
            "        print(json.dumps({'baseRefName': 'dev', 'headRefOid': os.environ['FAKE_HEAD'], 'author': {'login': 'alice'}, 'reviews': [], 'labels': []}))\n"
            "elif args[:1] == ['api'] and args[1].endswith('/files'):\n"
            "    print('docs/guide.md')\n"
            "elif args[:2] == ['pr', 'review']:\n"
            "    pass\n"
            "else:\n"
            "    sys.exit(1)\n"
        )
        gh.chmod(0o755)
        env = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "FAKE_HEAD": head})

        gate = run([sys.executable, "scripts/check/review_gate.py", "--pr", "10"], cwd=self.repo, env=env)
        self.assertNotEqual(gate.returncode, 0)
        self.assertFalse(check_cache.exists())
        self.assertFalse(lib_cache.exists())

        tier = run(["sh", "scripts/dev/review.sh", "--tier", "10"], cwd=self.repo, env=env)
        self.assertEqual(tier.returncode, 0, tier.stderr)
        self.assertFalse(check_cache.exists())
        self.assertFalse(lib_cache.exists())

        body = self.tmp / "body.md"
        body.write_text(f"Verdict: approve, reviewed by M, round 1, risk low, tier light, commit {head}\n")
        post = run(["sh", "scripts/dev/review.sh", "10", "--body-file", str(body)], cwd=self.repo, env=env)
        self.assertEqual(post.returncode, 0, post.stderr)
        self.assertFalse(check_cache.exists())
        self.assertFalse(lib_cache.exists())

        finish_env = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "FAKE_HEAD": head})
        finish = run(["sh", "scripts/dev/finish.sh", "10"], cwd=self.repo, env=finish_env)
        self.assertNotEqual(finish.returncode, 0)
        self.assertFalse(check_cache.exists())
        self.assertFalse(lib_cache.exists())

    def test_review_helper_and_release_helper(self) -> None:
        run(["git", "init", "-q", "-b", "dev"], cwd=self.repo)
        run(["git", "config", "user.email", "t@example.com"], cwd=self.repo)
        run(["git", "config", "user.name", "Test"], cwd=self.repo)
        run(["git", "add", "."], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)
        head = run(["git", "rev-parse", "HEAD"], cwd=self.repo).stdout.strip()

        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        log = self.tmp / "gh.log"
        gh = fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "open(os.environ['GH_LOG'], 'a').write(' '.join(args) + '\\n')\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    print(os.environ['FAKE_HEAD'])\n"
        )
        gh.chmod(0o755)
        env = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "GH_LOG": str(log), "FAKE_HEAD": head})

        bad_body = self.tmp / "bad.md"
        bad_body.write_text("LGTM\n")
        self.assertNotEqual(
            run(["sh", "scripts/dev/review.sh", "5", "--body-file", str(bad_body)], cwd=self.repo, env=env).returncode,
            0,
        )
        good_body = self.tmp / "good.md"
        good_body.write_text(f"Verdict: approve, reviewed by M, round 1, risk low, tier light, commit {head}\n")
        ok = run(["sh", "scripts/dev/review.sh", "5", "--body-file", str(good_body)], cwd=self.repo, env=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("pr review 5 --comment --body-file", log.read_text())

        mismatch = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "GH_LOG": str(log), "FAKE_HEAD": "0" * 40})
        self.assertNotEqual(
            run(["sh", "scripts/dev/review.sh", "5", "--body-file", str(good_body)], cwd=self.repo, env=mismatch).returncode,
            0,
        )

        # Test release.sh --dry-run against a bare origin with dev ahead of master.
        origin = self.tmp / "origin.git"
        run(["git", "init", "-q", "--bare", str(origin)])
        run(["git", "remote", "add", "origin", str(origin)], cwd=self.repo)
        run(["git", "push", "-q", "origin", "dev:refs/heads/master"], cwd=self.repo)
        (self.repo / "release_note.txt").write_text("r\n")
        run(["git", "add", "release_note.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "feat: next release"], cwd=self.repo)
        run(["git", "push", "-q", "origin", "dev:refs/heads/dev"], cwd=self.repo)
        dry = run(["sh", "scripts/dev/release.sh", "--dry-run"], cwd=self.repo, env=env)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn('would open "chore(release): merge dev into master"', dry.stderr)


class HookTest(unittest.TestCase):
    def make_repo(self) -> tuple[Path, Path]:
        tmp = Path(tempfile.mkdtemp(prefix="repo-standard-hook-"))
        repo = tmp / "r"
        subprocess.run(
            [sys.executable, str(STANDARD), "new", str(repo), "--name", "r"],
            check=True,
            capture_output=True,
            env=clean_git_env(),
        )
        run(["git", "config", "user.email", "t@example.com"], cwd=repo)
        run(["git", "config", "user.name", "Test"], cwd=repo)
        run(["git", "config", "core.hooksPath", "scripts/hooks"], cwd=repo)
        run(["git", "checkout", "-q", "-b", "feat/7-demo"], cwd=repo)
        return tmp, repo

    def test_commit_msg_attribution_and_human_mode(self) -> None:
        tmp, repo = self.make_repo()
        try:
            # Default require_attribution = false allows human commits without Co-Authored-By.
            (repo / "h.txt").write_text("h\n")
            run(["git", "add", "h.txt"], cwd=repo)
            human = run(["git", "commit", "-q", "-m", "feat: human change"], cwd=repo)
            self.assertEqual(human.returncode, 0, human.stderr)
            self.assertEqual(run(["sh", "scripts/check/commits.sh", "HEAD"], cwd=repo).returncode, 0)

            # Malformed Co-Authored-By is always rejected even when require_attribution = false.
            (repo / "x.txt").write_text("x\n")
            run(["git", "add", "x.txt"], cwd=repo)
            bad = run(["git", "commit", "-q", "-m", "feat: add x", "-m", "Co-Authored-By: no-reply <bad>"], cwd=repo)
            self.assertNotEqual(bad.returncode, 0)

            # Valid Co-Authored-By works and Refs #7 is placed before trailers.
            good = run(
                ["git", "commit", "-q", "-m", "feat: add x", "-m", "Co-Authored-By: Test Model <noreply@example.com>"],
                cwd=repo,
            )
            self.assertEqual(good.returncode, 0, good.stderr)
            body = run(["git", "log", "-1", "--format=%B"], cwd=repo).stdout
            self.assertIn("Refs #7", body)
            self.assertIn("Co-Authored-By: Test Model <noreply@example.com>", body)
            check = run(["sh", "scripts/check/commits.sh", "HEAD"], cwd=repo)
            self.assertEqual(check.returncode, 0, check.stderr)

            # Lowercase Co-authored-by trailer is accepted by hook and commits.sh; malformed one is rejected.
            (repo / "z.txt").write_text("z\n")
            run(["git", "add", "z.txt"], cwd=repo)
            bad_lower = run(["git", "commit", "-q", "-m", "feat: add z", "-m", "Co-authored-by: bad"], cwd=repo)
            self.assertNotEqual(bad_lower.returncode, 0)
            good_lower = run(
                ["git", "commit", "-q", "-m", "feat: add z", "-m", "Co-authored-by: Test Model <noreply@example.com>"],
                cwd=repo,
            )
            self.assertEqual(good_lower.returncode, 0, good_lower.stderr)
            check_lower = run(["sh", "scripts/check/commits.sh", "HEAD~1..HEAD"], cwd=repo)
            self.assertEqual(check_lower.returncode, 0, check_lower.stderr)

            # require_attribution = true rejects commits missing Co-Authored-By.
            cfg = repo / ".standard.toml"
            cfg.write_text(cfg.read_text().replace("require_attribution = false", "require_attribution = true"))
            (repo / "y.txt").write_text("y\n")
            run(["git", "add", "y.txt"], cwd=repo)
            missing = run(["git", "commit", "-q", "-m", "fix: unattributed"], cwd=repo)
            self.assertNotEqual(missing.returncode, 0)
            run(["git", "commit", "-q", "--no-verify", "-m", "fix: unattributed"], cwd=repo)
            check_bad = run(["sh", "scripts/check/commits.sh", "HEAD~1..HEAD"], cwd=repo)
            self.assertNotEqual(check_bad.returncode, 0)
            self.assertIn("Co-Authored-By", check_bad.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pre_push_clears_git_env_and_protects_parent_config(self) -> None:
        tmp, repo = self.make_repo()
        try:
            parent = tmp / "parent"
            parent.mkdir()
            run(["git", "init", "-q", "-b", "dev"], cwd=parent)
            run(["git", "config", "user.name", "Real User"], cwd=parent)
            run(["git", "config", "user.email", "real@example.com"], cwd=parent)

            (repo / "a.txt").write_text("a\n")
            run(["git", "add", "a.txt"], cwd=repo)
            run(["git", "commit", "-q", "-m", "feat: add a"], cwd=repo)
            # stack.sh mutates git config in its repo; if GIT_DIR leaks from pre-push, it would hit parent/.git/config.
            (repo / "scripts/check/stack.sh").write_text(
                "#!/bin/sh\nset -eu\ngit config user.name 'Leaked Test'\n"
            )
            (repo / "scripts/check/stack.sh").chmod(0o755)
            hook_env = clean_git_env({"GIT_DIR": str(parent / ".git")})
            proc = subprocess.run(
                ["sh", "scripts/hooks/pre-push"],
                cwd=repo,
                env=hook_env,
                input="refs/heads/feat/7-demo 1111111111111111111111111111111111111111 refs/heads/feat/7-demo 0000000000000000000000000000000000000000\n",
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(run(["git", "config", "user.name"], cwd=parent).stdout.strip(), "Real User")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_secrets_staged_invokes_gitleaks(self) -> None:
        tmp, repo = self.make_repo()
        try:
            fakebin = tmp / "bin"
            fakebin.mkdir()
            log = tmp / "gitleaks.log"
            gitleaks = fakebin / "gitleaks"
            gitleaks.write_text(
                "#!/bin/sh\n"
                'printf "%s\\n" "$*" > "$GL_LOG"\n'
                'exit "${GL_EXIT:-0}"\n'
            )
            gitleaks.chmod(0o755)
            env_ok = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "GL_LOG": str(log), "GL_EXIT": "0"})
            proc_ok = run(["sh", "scripts/check/secrets.sh", "--staged"], cwd=repo, env=env_ok)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertIn("--staged", log.read_text())

            env_fail = clean_git_env({"PATH": f"{fakebin}:{os.environ['PATH']}", "GL_LOG": str(log), "GL_EXIT": "1"})
            proc_fail = run(["sh", "scripts/check/secrets.sh", "--staged"], cwd=repo, env=env_fail)
            self.assertNotEqual(proc_fail.returncode, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class DocsTest(unittest.TestCase):
    def test_missing_link_fails(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="repo-standard-docs-"))
        try:
            repo = tmp / "r"
            subprocess.run(
                [sys.executable, str(STANDARD), "new", str(repo), "--name", "r"],
                check=True,
                capture_output=True,
                env=clean_git_env(),
            )
            (repo / ".agent-delegate/handoffs").mkdir(parents=True)
            (repo / ".agent-delegate/handoffs/deadbeef.md").write_text("[ignored](missing.md)\n")
            proc_ok = run([sys.executable, str(repo / "scripts/check/docs.py")], cwd=repo)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout)
            (repo / "docs/broken.md").write_text("[missing](nope.md)\n")
            proc = run([sys.executable, str(repo / "scripts/check/docs.py")], cwd=repo)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("missing link target", proc.stdout)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
