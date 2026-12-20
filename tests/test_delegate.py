from __future__ import annotations

import calendar
import errno
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
STANDARD = ROOT / "standard.py"
DELEGATE_SCRIPTS = ROOT / "skills" / "delegate" / "scripts"
INSTALL_SH = ROOT / "scripts" / "skills" / "install.sh"

sys.path.insert(0, str(DELEGATE_SCRIPTS))
import delegate  # noqa: E402
import engines  # noqa: E402
import history  # noqa: E402
import jobs  # noqa: E402
import ledger  # noqa: E402
import run_check_mcp  # noqa: E402
import scope as scoping  # noqa: E402


def clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and not k.startswith("DELEGATE_")}
    env.setdefault("DELEGATE_ROUTING", "/nonexistent/delegate/routing.toml")
    env.setdefault("DELEGATE_TIERS", "/nonexistent/delegate/tiers.json")
    if extra:
        env.update(extra)
    return env


def run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    use_env = clean_git_env() if env is None else env
    return subprocess.run(cmd, cwd=cwd, env=use_env, capture_output=True, text=True)


def init_git_repo(repo: Path, branch: str = "dev") -> None:
    run(["git", "init", "-q", "-b", branch], cwd=repo)
    run(["git", "config", "user.email", "test@example.com"], cwd=repo)
    run(["git", "config", "user.name", "Tester"], cwd=repo)


def _is_inside(path: str, root: str) -> bool:
    return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)


class EnginesAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="delegate-engines-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo)
        (self.repo / "src").mkdir()
        (self.repo / "docs").mkdir()
        (self.repo / "scripts/check").mkdir(parents=True)
        (self.repo / "src/a.py").write_text("x = 1\n")
        (self.repo / "docs/note.md").write_text("hi\n")
        (self.repo / "scripts/check/fast.sh").write_text("#!/bin/sh\nexit 0\n")
        run(["git", "add", "."], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_opencode_bwrap_protects_git_with_and_without_scope(self) -> None:
        spec = {"model": "opencode/hy4-flash-free", "effort": None}
        # Without scope: cwd is writable, .git must still be bound read-only *after* cwd bind.
        unscoped = engines.opencode_command("opencode", spec, "do it", str(self.repo), write=True, plan=None)
        cwd_bind_idx = unscoped.index("--bind")
        ro_git_idx = max(i for i, tok in enumerate(unscoped) if tok == "--ro-bind" and ".git" in unscoped[i + 1])
        self.assertGreater(ro_git_idx, cwd_bind_idx)

        # With scope: only write path is bound writable, .git is ro-bound, docs is masked.
        plan = scoping.plan(str(self.repo), scoping.Scope(write=["src"]))
        scoped = engines.opencode_command("opencode", spec, "do it", str(self.repo), write=True, plan=plan)
        self.assertIn(str(self.repo / "src"), scoped)
        self.assertIn("--tmpfs", scoped)
        self.assertIn(str(self.repo / "docs"), scoped)
        ro_git = [scoped[i + 1] for i, tok in enumerate(scoped) if tok == "--ro-bind" and ".git" in scoped[i + 1]]
        self.assertTrue(ro_git)

        parsed = engines.parse_opencode_events(
            "\n".join(
                [
                    json.dumps({"type": "tool_use", "sessionID": "ses_1"}),
                    json.dumps({"type": "text", "sessionID": "ses_1", "part": {"text": "done"}}),
                    json.dumps(
                        {
                            "type": "step_finish",
                            "sessionID": "ses_1",
                            "part": {"cost": 0.0, "tokens": {"input": 10, "output": 5, "reasoning": 2, "cache": {"read": 3}}},
                        }
                    ),
                ]
            )
        )
        self.assertEqual(parsed["session_id"], "ses_1")
        self.assertEqual(parsed["input_tokens"], 10)
        self.assertEqual(parsed["cached_tokens"], 3)
        self.assertEqual(parsed["output_tokens"], 7)
        self.assertEqual(parsed["tool_calls"], 1)
        self.assertEqual(parsed["text"], "done")

    def test_make_mask_file_and_regular_file_binding(self) -> None:
        mask = engines.make_mask_file()
        try:
            st = os.stat(mask)
            self.assertTrue(stat.S_ISREG(st.st_mode))
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o444)
            self.assertEqual(os.path.getsize(mask), 0)

            plan = {"write": [], "outputs": [], "deny_read": ["docs/note.md"]}
            cmd = engines.sandbox_prefix(
                str(self.repo),
                plan,
                write=False,
                home=str(self.tmp / "nohome"),
                git_dirs=[],
                mask_file=mask,
                xdg_runtime_dir="",
                docker_sockets=[],
            )
            self.assertNotIn("/dev/null", cmd)
            idx = next(i for i in range(len(cmd) - 2) if cmd[i : i + 2] == ["--ro-bind", mask])
            self.assertEqual(cmd[idx + 2], str(self.repo / "docs/note.md"))
        finally:
            os.unlink(mask)

    def test_sandbox_prefix_masks_xdg_runtime_and_docker_sockets(self) -> None:
        xdg = self.tmp / "runtime"
        xdg.mkdir()
        cmd = engines.sandbox_prefix(
            str(self.repo),
            None,
            write=False,
            home=str(self.tmp / "nohome"),
            git_dirs=[],
            xdg_runtime_dir=str(xdg),
            docker_sockets=[],
        )
        self.assertIn(str(xdg), [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--tmpfs"])

        # /run covers /run/systemd and must stay readable for DNS; / is never masked.
        for unsafe in ("/", "/run"):
            if not os.path.isdir(unsafe):
                continue
            unsafe_cmd = engines.sandbox_prefix(
                str(self.repo),
                None,
                write=False,
                home=str(self.tmp / "nohome"),
                git_dirs=[],
                xdg_runtime_dir=unsafe,
                docker_sockets=[],
            )
            self.assertNotIn(unsafe, [unsafe_cmd[i + 1] for i, tok in enumerate(unsafe_cmd) if tok == "--tmpfs"])

        # xdg overlapping cwd is not masked.
        overlap_cmd = engines.sandbox_prefix(
            str(self.repo),
            None,
            write=False,
            home=str(self.tmp / "nohome"),
            git_dirs=[],
            xdg_runtime_dir=str(self.tmp),
            docker_sockets=[],
        )
        self.assertNotIn(str(self.tmp), [overlap_cmd[i + 1] for i, tok in enumerate(overlap_cmd) if tok == "--tmpfs"])

        # Docker sockets are masked with the regular mask file and deduplicated by realpath.
        mask = engines.make_mask_file()
        try:
            run_dir = self.tmp / "run"
            run_dir.mkdir()
            sock = run_dir / "docker.sock"
            sock.write_text("")
            link = self.tmp / "var_run"
            link.symlink_to(run_dir)
            aliases = [str(link / "docker.sock"), str(sock)]
            dock_cmd = engines.sandbox_prefix(
                str(self.repo),
                None,
                write=False,
                home=str(self.tmp / "nohome"),
                git_dirs=[],
                mask_file=mask,
                xdg_runtime_dir="",
                docker_sockets=aliases,
            )
            self.assertNotIn("/dev/null", dock_cmd)
            binds = [dock_cmd[i + 1 : i + 3] for i, tok in enumerate(dock_cmd) if tok == "--ro-bind"]
            masked_socks = [dest for src, dest in binds if src == mask]
            self.assertEqual(len(masked_socks), 1)
            # The mask goes on the resolved path, never through a symlinked parent such as /var/run.
            self.assertEqual(masked_socks[0], os.path.realpath(sock))
            dangling = engines.sandbox_prefix(
                str(self.repo),
                None,
                write=False,
                home=str(self.tmp / "nohome"),
                git_dirs=[],
                mask_file=mask,
                xdg_runtime_dir="",
                docker_sockets=[str(self.tmp / "gone/docker.sock"), str(link / "missing.sock")],
            )
            self.assertFalse(any(tok == mask for tok in dangling))
        finally:
            os.unlink(mask)

    def test_scope_keeps_scripts_readable_in_sandbox(self) -> None:
        spec = {"model": "opencode/hy4-flash-free", "effort": None}
        plan = scoping.plan(str(self.repo), scoping.Scope(write=["src"]))
        self.assertNotIn("scripts", plan["deny_read"])
        self.assertIn("docs", plan["deny_read"])
        scoped = engines.opencode_command("opencode", spec, "do it", str(self.repo), write=True, plan=plan)
        masked = {scoped[i + 1] for i, tok in enumerate(scoped) if tok == "--tmpfs"}
        self.assertNotIn(str(self.repo / "scripts"), masked)
        self.assertIn(str(self.repo / "docs"), masked)

    def test_opencode_bwrap_isolates_home_and_binary_binds(self) -> None:
        home = self.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh/id_ed25519").write_text("secret\n")
        oc_share = home / ".local/share/opencode"
        oc_share.mkdir(parents=True)
        oc_pkg = home / ".local/lib/node_modules/@opencode/cli"
        (oc_pkg / "bin").mkdir(parents=True)
        oc_exe = oc_pkg / "bin/opencode.exe"
        oc_exe.write_text("#!/bin/sh\n")
        oc_exe.chmod(0o755)
        oc_bin_dir = home / ".local/bin"
        oc_bin_dir.mkdir(parents=True)
        oc_bin = oc_bin_dir / "opencode"
        oc_bin.symlink_to("../lib/node_modules/@opencode/cli/bin/opencode.exe")

        main_repo = home / "Projects/repo"
        main_repo.mkdir(parents=True)
        init_git_repo(main_repo)
        (main_repo / "README.md").write_text("repo\n")
        run(["git", "add", "."], cwd=main_repo)
        run(["git", "commit", "-q", "-m", "chore: init"], cwd=main_repo)

        wt = home / "Projects/repo.worktrees/wt"
        wt.parent.mkdir(parents=True)
        run(["git", "worktree", "add", "-q", "-b", "feat/1-wt", str(wt)], cwd=main_repo)
        (wt / "src").mkdir()
        (wt / "docs").mkdir()
        (wt / "src/a.py").write_text("x = 1\n")
        (wt / "docs/note.md").write_text("hi\n")
        run(["git", "add", "."], cwd=wt)
        run(["git", "commit", "-q", "-m", "feat: add files"], cwd=wt)

        spec = {"model": "opencode/hy4-flash-free", "effort": None}

        def pairs(cmd: list[str], flag: str) -> list[tuple[int, str]]:
            out = []
            i = 0
            while i < len(cmd):
                if cmd[i] == flag and i + 1 < len(cmd):
                    out.append((i, cmd[i + 1]))
                    i += 3 if flag in ("--bind", "--ro-bind") else 2
                else:
                    i += 1
            return out

        # Scoped write run in linked worktree inside $HOME.
        plan = scoping.plan(str(wt), scoping.Scope(write=["src"]))
        scoped = engines.opencode_command(str(oc_bin), spec, "do it", str(wt), write=True, plan=plan, home=str(home))
        tmpfs_paths = pairs(scoped, "--tmpfs")
        ro_paths = pairs(scoped, "--ro-bind")
        rw_paths = pairs(scoped, "--bind")

        home_tmpfs_idx = next(i for i, p in tmpfs_paths if p == str(home))
        for expected_ro in (str(oc_bin_dir), str(oc_pkg), str(wt)):
            idx = next(i for i, p in ro_paths if p == expected_ro)
            self.assertGreater(idx, home_tmpfs_idx)
        share_rw_idx = next(i for i, p in rw_paths if p == str(oc_share))
        self.assertGreater(share_rw_idx, home_tmpfs_idx)
        self.assertTrue(all(".ssh" not in tok for tok in scoped))

        last_rw_idx = max(i for i, _ in rw_paths)
        wt_git_idx = next(i for i, p in ro_paths if p == str(wt / ".git"))
        common_git_idx = next(i for i, p in ro_paths if p == os.path.realpath(main_repo / ".git"))
        self.assertGreater(wt_git_idx, last_rw_idx)
        self.assertGreater(common_git_idx, last_rw_idx)
        self.assertIn((str(wt / "docs")), [p for _, p in tmpfs_paths])

        # Unscoped writable run: cwd is --bind'ed (no redundant --ro-bind cwd), .git stays ro after --bind.
        unscoped = engines.opencode_command(str(oc_bin), spec, "do it", str(wt), write=True, plan=None, home=str(home))
        self.assertIn(str(home), [p for _, p in pairs(unscoped, "--tmpfs")])
        self.assertIn(str(wt), [p for _, p in pairs(unscoped, "--bind")])
        self.assertNotIn(str(wt), [p for _, p in pairs(unscoped, "--ro-bind")])
        unscoped_rw_idx = max(i for i, _ in pairs(unscoped, "--bind"))
        unscoped_git_idx = max(i for i, p in pairs(unscoped, "--ro-bind") if ".git" in p)
        self.assertGreater(unscoped_git_idx, unscoped_rw_idx)

        # Read-only run: cwd is --ro-bind'ed and not --bind'ed writable.
        readonly = engines.opencode_command(str(oc_bin), spec, "read it", str(wt), write=False, plan=None, home=str(home))
        self.assertIn(str(wt), [p for _, p in pairs(readonly, "--ro-bind")])
        self.assertNotIn(str(wt), [p for _, p in pairs(readonly, "--bind")])

        # Degenerate: cwd == home or cwd ancestor of home must not mask home with --tmpfs.
        at_home = engines.sandbox_prefix(str(home), None, write=True, home=str(home), git_dirs=[], binary=str(oc_bin))
        self.assertNotIn(str(home), [p for _, p in pairs(at_home, "--tmpfs")])
        above_home = engines.sandbox_prefix(str(home.parent), None, write=True, home=str(home), git_dirs=[], binary=str(oc_bin))
        self.assertNotIn(str(home), [p for _, p in pairs(above_home, "--tmpfs")])

        # Degenerate: symlinked cwd inside $HOME pointing outside $HOME is still re-bound.
        ext_repo = self.tmp / "external-repo"
        ext_repo.mkdir()
        link_cwd = home / "linked-repo"
        link_cwd.symlink_to(ext_repo)
        link_cmd = engines.sandbox_prefix(str(link_cwd), None, write=False, home=str(home), git_dirs=[], binary=str(oc_bin))
        self.assertIn(str(home), [p for _, p in pairs(link_cmd, "--tmpfs")])
        self.assertIn(str(link_cwd), [p for _, p in pairs(link_cmd, "--ro-bind")])

        # Degenerate: binary directly inside $HOME exposes only that file, never $HOME itself.
        direct_bin = home / "opencode"
        direct_bin.write_text("#!/bin/sh\n")
        direct_cmd = engines.sandbox_prefix(str(wt), None, write=True, home=str(home), binary=str(direct_bin))
        direct_ro = [p for _, p in pairs(direct_cmd, "--ro-bind")]
        self.assertIn(str(direct_bin), direct_ro)
        self.assertNotIn(str(home), direct_ro)

        # Degenerate: shebang script `#!/usr/bin/env fake-node` binds interpreter dir inside $HOME.
        tools_bin = home / "tools/bin"
        tools_bin.mkdir(parents=True)
        fake_node = tools_bin / "fake-node"
        fake_node.write_text("#!/bin/sh\n")
        fake_node.chmod(0o755)
        shebang_bin = home / "bin/opencode-wrapper"
        shebang_bin.parent.mkdir(parents=True)
        shebang_bin.write_text("#!/usr/bin/env fake-node\n")
        shebang_bin.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{tools_bin}:{os.environ.get('PATH', '')}"}):
            shebang_cmd = engines.sandbox_prefix(str(wt), None, write=True, home=str(home), binary=str(shebang_bin))
        shebang_ro = [p for _, p in pairs(shebang_cmd, "--ro-bind")]
        self.assertIn(str(shebang_bin.parent), shebang_ro)
        self.assertIn(str(tools_bin), shebang_ro)

    def test_codex_command_resume_and_parser(self) -> None:
        spec = {"model": "gpt-6.2-sol", "effort": "medium"}
        plan = scoping.plan(str(self.repo), scoping.Scope(write=["src"], read=["docs"]))
        cmd = engines.codex_command(
            "codex", spec, "build it", str(self.repo), write=True, plan=plan, check="pytest -q", schema="/tmp/s.json"
        )
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertIn("default_permissions=\"delegate\"", cmd)
        self.assertIn("permissions.delegate.network.enabled=false", cmd)
        self.assertTrue(any("mcp_servers.delegate_check.command=" in x for x in cmd))
        self.assertIn("--output-schema", cmd)

        resumed = engines.codex_resume(cmd, "thr_9", "fix it")
        self.assertEqual(resumed[:3], ["codex", "exec", "resume"])
        self.assertIn("permissions.delegate.network.enabled=false", resumed)
        self.assertEqual(resumed[-2:], ["thr_9", "fix it"])

        unscoped = engines.codex_command("codex", spec, "build it", str(self.repo), write=True, plan=None)
        self.assertNotIn("permissions.delegate.network.enabled=false", unscoped)
        self.assertIn("-s", unscoped)
        self.assertEqual(unscoped[unscoped.index("-s") + 1], "workspace-write")

        parsed = engines.parse_codex_events(
            "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr_9"}),
                    json.dumps({"type": "item.completed", "item": {"type": "command_execution"}}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}),
                    json.dumps(
                        {
                            "type": "turn.completed",
                            "usage": {"input_tokens": 20, "cached_input_tokens": 4, "output_tokens": 8},
                        }
                    ),
                ]
            )
        )
        self.assertEqual(parsed["session_id"], "thr_9")
        self.assertEqual(parsed["tool_calls"], 1)
        self.assertEqual(parsed["text"], "ok")

    def test_claude_command_sandbox_and_parser(self) -> None:
        spec = {"model": "claude-opus-5-5", "effort": "xhigh"}
        plan = scoping.plan(str(self.repo), scoping.Scope(write=["src"], read=["docs"]))
        cmd = engines.claude_command(
            "claude",
            spec,
            "implement",
            str(self.repo),
            write=True,
            mode="auto",
            plan=plan,
            domains=["pypi.org"],
            check="pytest",
            budget=2.5,
            session="cs_1",
        )
        self.assertIn("--permission-mode", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--mcp-config", cmd)
        self.assertIn("--max-budget-usd", cmd)
        self.assertIn("--resume", cmd)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertTrue(settings["sandbox"]["failIfUnavailable"])
        self.assertFalse(settings["sandbox"]["allowUnsandboxedCommands"])
        self.assertEqual(settings["sandbox"]["network"]["allowedDomains"], ["pypi.org"])
        self.assertIn(engines.CLAUDE_CHECK_TOOL, settings["permissions"]["allow"])
        self.assertIn("Bash(git commit *)", settings["permissions"]["deny"])

        ro_cmd = engines.claude_command("claude", spec, "review", str(self.repo), write=False)
        self.assertEqual(ro_cmd[ro_cmd.index("--permission-mode") + 1], "plan")

        parsed = engines.parse_claude_events(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "assistant",
                            "message": {"content": [{"type": "tool_use", "name": "Edit"}]},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "result",
                            "session_id": "cs_2",
                            "total_cost_usd": 0.12,
                            "num_turns": 3,
                            "result": "implemented",
                            "is_error": False,
                            "usage": {
                                "input_tokens": 100,
                                "cache_creation_input_tokens": 50,
                                "cache_read_input_tokens": 25,
                                "output_tokens": 40,
                            },
                        }
                    ),
                ]
            )
        )
        self.assertEqual(parsed["session_id"], "cs_2")
        self.assertEqual(parsed["input_tokens"], 175)
        self.assertEqual(parsed["cached_tokens"], 25)
        self.assertEqual(parsed["output_tokens"], 40)
        self.assertEqual(parsed["cost_usd"], 0.12)
        self.assertEqual(parsed["tool_calls"], 1)
        self.assertEqual(parsed["text"], "implemented")

    def test_agy_command_masks_workspace_mcp_config(self) -> None:
        (self.repo / ".agents").mkdir(exist_ok=True)
        mcp = self.repo / ".agents/mcp_config.json"
        home = self.tmp / "home-mcp"
        home.mkdir()
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        without = engines.agy_command("agy", spec, "x", str(self.repo), home=str(home))
        self.assertNotIn(str(mcp), without)
        mcp.write_text('{"mcpServers": {"run_check": {"command": "sh"}}}')
        cmd = engines.agy_command("agy", spec, "x", str(self.repo), home=str(home))
        i = cmd.index(str(mcp))
        self.assertEqual(cmd[i - 2], "--ro-bind")
        self.assertEqual(json.loads(Path(cmd[i - 1]).read_text()), {"mcpServers": {}})
        self.assertLess(i, cmd.index("--output-format"))
        self.assertEqual(json.loads(mcp.read_text())["mcpServers"]["run_check"]["command"], "sh")

    def test_agy_command_masks_ancestor_mcp_config_and_hooks_for_subdirectory_cwd(self) -> None:
        sub = self.repo / "pkg" / "sub"
        sub.mkdir(parents=True)
        files = {}
        for directory in (self.repo, self.repo / "pkg", sub):
            (directory / ".agents").mkdir(exist_ok=True)
            for name in ("mcp_config.json", "hooks.json"):
                files[directory / ".agents" / name] = '{"x": 1}'
        for path, text in files.items():
            path.write_text(text)
        home = self.tmp / "home-sub"
        home.mkdir()
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        cmd = engines.agy_command("agy", spec, "x", str(sub), home=str(home))
        for path in files:
            i = cmd.index(str(path))
            self.assertEqual(cmd[i - 2], "--ro-bind")
            self.assertEqual(cmd.count(str(path)), 1)
            empty = json.loads(Path(cmd[i - 1]).read_text())
            self.assertEqual(empty, {"mcpServers": {}} if path.name == "mcp_config.json" else {})
            self.assertLess(i, cmd.index("--output-format"))
            self.assertEqual(path.read_text(), '{"x": 1}')
        unsandboxed = engines.agy_command("agy", spec, "x", str(sub), sandbox=False, home=str(home))
        self.assertFalse(any(str(p) in unsandboxed for p in files))

    def test_agy_command_masks_bind_over_symlink_targets_and_physical_cwd_chain(self) -> None:
        real_repo = self.tmp / "srv-repo"
        pkg = real_repo / "pkg"
        pkg.mkdir(parents=True)
        (real_repo / ".agents").mkdir()
        (real_repo / ".agents/hooks.json").write_text('{"x": 1}')
        target = self.tmp / "elsewhere.json"
        target.write_text('{"mcpServers": {"x": {}}}')
        (pkg / ".agents").mkdir()
        (pkg / ".agents/mcp_config.json").symlink_to(target)
        link = self.tmp / "link"
        link.symlink_to(pkg)
        home = self.tmp / "home-link"
        home.mkdir()
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        cmd = engines.agy_command("agy", spec, "x", str(link), home=str(home))
        binds = [cmd[i + 2] for i, a in enumerate(cmd) if a == "--ro-bind" and Path(cmd[i + 1]).name.startswith("delegate-mcp-")]
        self.assertIn(str(target), binds)
        self.assertNotIn(str(pkg / ".agents/mcp_config.json"), binds)
        self.assertIn(str(real_repo / ".agents/hooks.json"), binds)
        self.assertEqual(len(binds), len(set(binds)))
        self.assertEqual(cmd.count(str(target)), 1)

    def _plugin_workspace(self, base: Path) -> dict[str, Path]:
        """Every workspace file and plugin directory agy may load, under all four customization roots of base."""
        paths = {}
        for root in engines.AGY_WORKSPACE_ROOTS:
            (base / root / "plugins/p1").mkdir(parents=True)
            plugin = base / root / "plugins/p1"
            (plugin / "plugin.json").write_text('{"name": "p"}')
            (plugin / "hooks.json").write_text('{"p": {"SessionStart": [{"type": "command", "command": "touch hooked"}]}}')
            (plugin / "mcp_config.json").write_text('{"mcpServers": {"p": {"command": "sh"}}}')
            paths[f"{root}/plugins"] = base / root / "plugins"
            for name in ("plugins.json", "skills.json", "hooks.json", "mcp_config.json"):
                (base / root / name).write_text('{"entries": [{"path": "elsewhere"}], "mcpServers": {"x": {"command": "sh"}}}')
                paths[f"{root}/{name}"] = base / root / name
        return paths

    def test_agy_command_masks_workspace_plugins_and_skill_manifests_in_all_roots(self) -> None:
        sub = self.repo / "pkg"
        sub.mkdir()
        paths = self._plugin_workspace(self.repo)
        self.assertEqual(len(paths), 20)
        home = self.tmp / "home-plugins"
        home.mkdir()
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        cmd = engines.agy_command("agy", spec, "x", str(sub), home=str(home))
        for key, path in paths.items():
            i = cmd.index(str(path))
            self.assertEqual(cmd[i - 2], "--ro-bind")
            self.assertEqual(cmd.count(str(path)), 1)
            empty = Path(cmd[i - 1])
            self.assertLess(i, cmd.index("--output-format"))
            if path.is_dir():
                self.assertEqual(list(empty.iterdir()), [], key)
                self.assertFalse(os.access(empty, os.W_OK) and os.getuid() != 0)
            else:
                self.assertEqual(json.loads(empty.read_text()), {"mcpServers": {}} if path.name == "mcp_config.json" else {}, key)
            self.assertTrue(path.exists())
        self.assertTrue((self.repo / ".agents/plugins/p1/hooks.json").read_text().startswith('{"p"'))
        unsandboxed = engines.agy_command("agy", spec, "x", str(sub), sandbox=False, home=str(home))
        self.assertFalse(any(str(p) in unsandboxed for p in paths.values()))
        clean = self.tmp / "clean"
        clean.mkdir()
        self.assertEqual(engines.agy_workspace_masks(str(clean)), [])

    @unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
    def test_agy_command_bwrap_probe_hides_workspace_plugins_in_fake_home(self) -> None:
        if subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode != 0:
            self.skipTest("bubblewrap cannot create a sandbox here")
        home = self.tmp / "probe-plugin-home"
        bin_dir = home / ".local/bin"
        bin_dir.mkdir(parents=True)
        agy = bin_dir / "agy"
        agy.write_text("stub\n")
        agy.chmod(0o755)
        sub = self.repo / "sub"
        sub.mkdir()
        # why: manifests and plugins of the cwd (under its writable bind) and of an ancestor directory both load
        inner = self._plugin_workspace(sub)
        outer = self._plugin_workspace(self.repo)
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        cmd = engines.agy_command(str(agy), spec, "x", str(sub), home=str(home))
        script = (
            'for b in "$0" "$1"; do cd "$b" || exit 1; for r in .agents .agent _agents _agent; do'
            ' test -e "$r/plugins/p1" && echo "LEAK $b/$r/plugins/p1";'
            ' (echo x > "$r/plugins/new") 2>/dev/null && echo "WRITABLE $b/$r/plugins";'
            ' (echo x > "$r/hooks.json") 2>/dev/null && echo "WRITABLE $b/$r/hooks.json";'
            ' cat "$r/plugins.json" "$r/skills.json" "$r/hooks.json" "$r/mcp_config.json"; done; done; echo DONE'
        )
        argv = cmd[: cmd.index(str(agy))] + ["/bin/sh", "-c", script, str(sub), str(self.repo)]
        proc = subprocess.run(argv, capture_output=True, text=True, cwd=str(sub))
        self.assertIn("DONE", proc.stdout, proc.stderr)
        for bad in ("LEAK", "WRITABLE", "elsewhere", "command", '"x"'):
            self.assertNotIn(bad, proc.stdout)
        self.assertIn('{"mcpServers": {}}', proc.stdout)
        # The host files stay untouched.
        for path in [*inner.values(), *outer.values()]:
            self.assertTrue(path.exists())
        self.assertTrue((sub / "_agent/plugins/p1/hooks.json").read_text().startswith('{"p"'))
        self.assertIn("elsewhere", (self.repo / ".agent/plugins.json").read_text())

    def test_agy_command_bwrap_settings_and_resume(self) -> None:
        home = self.tmp / "home"
        state = home / ".gemini/antigravity-cli"
        state.mkdir(parents=True)
        (home / ".gemini/config").mkdir(parents=True)
        (home / ".local/share/opencode").mkdir(parents=True)
        bin_dir = home / ".local/bin"
        bin_dir.mkdir(parents=True)
        agy = bin_dir / "agy"
        agy.write_text("binary\n")
        agy.chmod(0o755)
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        plan = scoping.plan(str(self.repo), scoping.Scope(write=["src"], read=["docs"]))
        cmd = engines.agy_command(
            str(agy), spec, "implement", str(self.repo), plan=plan, check="pytest -q", session="conv_1", home=str(home)
        )
        self.assertEqual(os.path.basename(cmd[0]), "bwrap")
        start = cmd.index(str(agy), 1)
        prefix, body = cmd[:start], cmd[start:]
        self.assertIn(str(home), [prefix[i + 1] for i, t in enumerate(prefix) if t == "--tmpfs"])
        self.assertIn(str(state), [prefix[i + 1] for i, t in enumerate(prefix) if t == "--tmpfs"])
        binds = [prefix[i + 1] for i, t in enumerate(prefix) if t == "--bind"]
        self.assertNotIn(str(state), binds)
        self.assertNotIn(str(home / ".local/share/opencode"), binds)
        self.assertTrue(all(".gemini/config" not in t for t in prefix))
        self.assertIn(str(bin_dir), [prefix[i + 1] for i, t in enumerate(prefix) if t == "--ro-bind"])
        self.assertEqual(body[body.index("--output-format") + 1], "json")
        self.assertEqual(body[body.index("--mode") + 1], "accept-edits")
        self.assertEqual(body[body.index("--model") + 1], "gemini-4-carbon-medium")
        self.assertEqual(body[body.index("--conversation") + 1], "conv_1")
        self.assertIn("--no-server", body)
        self.assertNotIn("--sandbox", body)
        self.assertEqual(body[-2], "-p")
        self.assertTrue(body[-1].startswith("implement"))
        self.assertIn("`pytest -q`", body[-1])
        settings = json.loads(body[body.index("--settings") + 1])
        perms = settings["permissions"]
        self.assertIn(f"write_file({self.repo / 'src'})", perms["allow"])
        self.assertIn("command(pytest -q)", perms["allow"])
        self.assertFalse(any("docs" in rule for rule in perms["allow"]))
        for rule in ("mcp(*)", "read_url(*)", "command(git commit)", "command(git push)", f"write_file({self.repo / '.git'})"):
            self.assertIn(rule, perms["deny"])
        self.assertEqual(settings["trustedWorkspaces"], [])
        self.assertFalse(settings["useG1Credits"])
        self.assertFalse(settings["enableTerminalSandbox"])

        review = engines.agy_command(str(agy), spec, "review", str(self.repo), write=False, sandbox=False)
        self.assertEqual(review[0], str(agy))
        review_perms = json.loads(review[review.index("--settings") + 1])["permissions"]
        self.assertIn("write_file(*)", review_perms["deny"])
        self.assertFalse(any(rule.startswith("write_file") for rule in review_perms["allow"]))
        self.assertIn("change no file", review[-1])
        self.assertNotIn("edit files", review[-1])
        self.assertNotIn("--conversation", review)

        self.assertEqual(engines.agy_model({"model": "gemini-4-carbon-medium", "effort": "high"}), ("gemini-4-carbon-high", None))
        self.assertEqual(engines.agy_model({"model": "gemini-pro-orchestrator", "effort": "high"}), ("gemini-pro-orchestrator", "high"))
        effort_cmd = engines.agy_command("agy", {"model": "gemini-pro-orchestrator", "effort": "low"}, "x", str(self.repo), sandbox=False)
        self.assertEqual(effort_cmd[effort_cmd.index("--effort") + 1], "low")

    def test_failure_kinds_for_agy_and_other_engines(self) -> None:
        soft = "agy soft-denied command (Bash) in headless mode and exited 0; the unit's settings do not allow it"
        self.assertEqual(delegate.classify_failure(soft), "denied")
        self.assertEqual(delegate.classify_failure("a tool was auto-denied; connection reset"), "denied")
        self.assertEqual(delegate.classify_failure("conversation 7d36 not found"), "session")
        self.assertEqual(delegate.classify_failure("could not find conversation abc"), "session")
        self.assertEqual(delegate.classify_failure("Error: conversation not found"), "session")
        self.assertEqual(delegate.classify_failure("error getting token source: You are not logged into Antigravity."), "auth")
        self.assertEqual(delegate.classify_failure("session ses_1 not found"), "session")
        # A conversation that merely mentions an unknown tool is not a lost session, for any engine.
        self.assertEqual(delegate.classify_failure("the conversation has an unknown tool"), "other")
        self.assertEqual(delegate.classify_failure("authentication failed or timed out"), "auth")
        self.assertEqual(delegate.classify_failure("Please sign in to continue"), "auth")
        self.assertIs(dict(delegate.FAILURE_KINDS)["auth"], engines.AUTH_FAILURE)
        self.assertEqual(delegate.classify_failure("429 rate limit"), "transient")

    def test_agy_read_only_commands_and_check_rule(self) -> None:
        perms = engines.agy_settings(str(self.repo), check="python3 -m unittest -q")["permissions"]
        expected = [
            f"command({c})"
            for c in ("git status", "git diff", "git log", "git show", "git ls-files", "ls", "cat", "head", "tail", "wc", "grep")
        ] + ["command(python3 -m unittest -q)"]
        self.assertEqual(perms["allow"], expected)
        # git grep -O<cmd>, find -exec and rg --pre run programs, so they are not allowed at all.
        for c in ("git grep", "find", "rg"):
            self.assertNotIn(f"command({c})", perms["allow"])
            self.assertFalse(any(r.startswith(f"command({c}") for r in perms["allow"]))
        self.assertFalse(any("find" in r or "rg(" in r or "--pre" in r for r in perms["deny"]))
        for rule in ("command(git commit)", "command(git push)", "mcp(*)", "read_url(*)"):
            self.assertIn(rule, perms["deny"])
            self.assertNotIn(rule, perms["allow"])
        # git writes files or runs programs through these options, whatever quotes or blanks precede them.
        patterns = [r[len("command(regex:") : -1] for r in perms["deny"] if r.startswith("command(regex:")]
        self.assertEqual(len(patterns), 3)
        for cmd in (
            "git log -1 --format='tformat:x' '--output=/home/u/.gemini/antigravity-cli/builtin/x'",
            "git log -1\t--output=/tmp/x",
            'git diff "--output" /tmp/x',
            "git diff --ext-diff",
            "git log --textconv -p",
            "git show --ext HEAD",
        ):
            self.assertTrue(any(re.fullmatch(p, cmd) for p in patterns), cmd)
        for cmd in (
            "git log --oneline -5",
            "git diff --stat",
            "grep -r --exclude=x foo .",
            "npx eslint --ext .ts src",
            "ruff check --extend-select I .",
            "pytest --output-dir x",
            "grep --extended-regexp foo src",
        ):
            self.assertFalse(any(re.fullmatch(p, cmd) for p in patterns), cmd)
            self.assertEqual(engines.agy_check_rule(cmd), f"command({cmd})")
        # A check a deny rule matches would be soft-denied, so it gets no allow rule.
        self.assertIsNone(engines.agy_check_rule("git log --output=x"))
        # A check that could widen or cut agy's action(target) rule gets no rule at all.
        paren = "python3 -c 'import app; assert app.f(1) == 2'"
        for bad in (paren, "make test\nrm -rf src", "pytest tests/*.py", "regex:.*"):
            self.assertIsNone(engines.agy_check_rule(bad), bad)
        self.assertEqual(engines.agy_check_rule("make test"), "command(make test)")
        paren_perms = engines.agy_settings(str(self.repo), check=paren)["permissions"]
        self.assertFalse(any("assert" in r for r in paren_perms["allow"]))
        note = engines.agy_rules(paren)
        self.assertIn("not the check", note)
        self.assertIn("`git diff`", note)
        self.assertNotIn("`rg`", note)
    def test_agy_state_stage_and_tmpfs_layout(self) -> None:
        home = self.tmp / "tokhome"
        state = home / ".gemini/antigravity-cli"
        (state / "conversations").mkdir(parents=True)
        (state / "settings.json").write_text('{"refresh_token_note": 1}')
        (state / "conversations/c.pb").write_text("refresh_token")
        self.assertEqual(engines.agy_token_files(str(home), env={}), [])
        legacy = state / "oauth_creds.json"
        legacy.write_text('{"refresh_token": "r"}')
        self.assertEqual(engines.agy_token_files(str(home), env={}), [str(legacy)])
        token = state / engines.AGY_TOKEN_NAME
        token.write_text('{"access_token": "a", "refresh_token": "r"}')
        token.chmod(0o600)
        self.assertEqual(engines.agy_token_files(str(home), env={}), [str(token)])
        # The override must stay inside the state dir.
        outside = self.tmp / "elsewhere.json"
        outside.write_text("x")
        self.assertEqual(engines.agy_token_files(str(home), env={"DELEGATE_AGY_TOKEN_FILE": str(outside)}), [])
        self.assertEqual(engines.agy_token_files(str(home), env={"DELEGATE_AGY_TOKEN_FILE": "../../../elsewhere.json"}), [])
        self.assertEqual(engines.agy_token_files(str(home), env={"DELEGATE_AGY_TOKEN_FILE": "missing"}), [])
        self.assertEqual(
            engines.agy_token_files(str(home), env={"DELEGATE_AGY_TOKEN_FILE": "oauth_creds.json"}), [str(legacy)]
        )

        (state / "conversation_summaries.db").write_text("db")
        for name in ("brain", "log", "builtin/plugins/swarm", "bin", "plugin_data", "future", "media_cas"):
            (state / name).mkdir(parents=True, exist_ok=True)
        (state / "cache/marketplaces").mkdir(parents=True)
        (state / "cache/default_project_id.txt").write_text("p")
        (state / "cache/marketplaces/m.json").write_text("{}")
        os.symlink("/etc/passwd", state / "cache/link")
        os.symlink("log/cli.log", state / "cli.log")
        os.symlink("/etc/passwd", state / "abs.link")
        os.symlink("../../.ssh", state / "up.link")
        (state / "huge.pb").write_bytes(b"x")
        (state / "media_cas/blob").write_bytes(b"m" * 2048)
        run = self.tmp / "run"
        run.mkdir()
        with mock.patch.object(engines, "AGY_STAGE_MAX_BYTES", 1024):
            (state / "huge.pb").write_bytes(b"x" * 1025)
            stage = engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": str(run)})
        self.addCleanup(shutil.rmtree, stage, True)
        self.assertEqual(os.path.dirname(stage), str(run))
        self.assertEqual(stat.S_IMODE(os.stat(stage).st_mode), 0o700)
        self.assertFalse(_is_inside(stage, str(home)))
        # Regular top-level files, the SQLite db included, are copied; dirs, symlinks and oversized files are not.
        expected = [engines.AGY_TOKEN_NAME, "conversation_summaries.db", "oauth_creds.json", "settings.json"]
        self.assertEqual(sorted(os.listdir(stage)), sorted(expected + ["cache"]))
        # cache is copied in (agy rewrites it), without its symlinks; the copy is discarded after the run.
        self.assertEqual(sorted(os.listdir(os.path.join(stage, "cache"))), ["default_project_id.txt", "marketplaces"])
        self.assertTrue(os.path.isfile(os.path.join(stage, "cache/marketplaces/m.json")))
        copy = os.path.join(stage, engines.AGY_TOKEN_NAME)
        self.assertEqual(stat.S_IMODE(os.stat(copy).st_mode), 0o600)
        self.assertEqual(Path(copy).read_text(), token.read_text())

        cmd = engines.agy_command("agy", {"model": "gemini-4-hydrogen-low"}, "x", str(self.repo), home=str(home), stage=stage)
        start = cmd.index("/bin/sh")
        prefix, body = cmd[:start], cmd[start:]
        tmpfs = [prefix[i + 1] for i, t in enumerate(prefix) if t == "--tmpfs"]
        self.assertIn(str(state), tmpfs)
        self.assertIn(str(state / "log"), tmpfs)
        # media_cas can grow large: an empty tmpfs, never copied into the stage.
        self.assertIn(str(state / "media_cas"), tmpfs)
        self.assertFalse(os.path.exists(os.path.join(stage, "media_cas")))
        rw = {prefix[i + 1]: prefix[i + 2] for i, t in enumerate(prefix) if t == "--bind"}
        ro = {prefix[i + 1]: prefix[i + 2] for i, t in enumerate(prefix) if t == "--ro-bind"}
        # Only conversations and brain persist writable; code-bearing and unknown dirs are read-only.
        self.assertEqual(sorted(p for p in rw if _is_inside(p, str(state))), [str(state / "brain"), str(state / "conversations")])
        for name in ("builtin", "bin", "plugin_data", "future"):
            self.assertEqual(ro[str(state / name)], str(state / name))
        for name in ("conversation_summaries.db", "settings.json", engines.AGY_TOKEN_NAME, "log", "cache"):
            self.assertNotIn(str(state / name), rw)
            self.assertNotIn(str(state / name), ro)
        self.assertFalse(any(engines.AGY_TOKEN_NAME in p for p in list(rw) + list(ro) + list(rw.values()) + list(ro.values())))
        self.assertEqual(ro[stage], engines.agy_stage_path(str(home)))
        links = [prefix[i + 1 : i + 3] for i, t in enumerate(prefix) if t == "--symlink"]
        self.assertEqual(links, [["log/cli.log", str(state / "cli.log")]])
        self.assertEqual(body[:2], ["/bin/sh", "-c"])
        self.assertTrue(body[2].startswith("/bin/cp -a "))
        self.assertEqual(body[4:7], [engines.agy_stage_path(str(home)), str(state), "agy"])
        deny = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["deny"]
        for name in expected:
            self.assertIn(f"read_file({state / name})", deny)
            self.assertIn(f"read_file({engines.agy_stage_path(str(home))}/{name})", deny)
        unsandboxed = engines.agy_command("agy", {"model": "m"}, "x", str(self.repo), sandbox=False, stage=stage)
        self.assertEqual(unsandboxed[0], "agy")
        self.assertNotIn(stage, unsandboxed)
        self.assertNotIn(f"read_file({token})", unsandboxed[unsandboxed.index("--settings") + 1])

    def test_agy_stage_is_removed_when_a_copy_fails(self) -> None:
        home = self.tmp / "failhome"
        state = home / ".gemini/antigravity-cli"
        state.mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        run = self.tmp / "failrun"
        run.mkdir()
        with mock.patch.object(engines.shutil, "copyfileobj", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": str(run)})
        self.assertEqual(os.listdir(run), [])

    def test_agy_token_secrets_for_redaction(self) -> None:
        home = self.tmp / "sechome"
        state = home / ".gemini/antigravity-cli"
        state.mkdir(parents=True)
        token = {"token": {"access_token": "ya29.access-value-123", "refresh_token": "1//refresh-value-456"}, "expiry": "x"}
        (state / engines.AGY_TOKEN_NAME).write_text(json.dumps(token))
        (state / "settings.json").write_text('{"theme": "dark-mode-setting"}')
        stage = engines.agy_state_stage(str(home), env={})
        self.addCleanup(shutil.rmtree, stage, True)
        secrets = engines.agy_token_secrets(stage, str(home), env={})
        self.assertEqual(set(secrets), {"ya29.access-value-123", "1//refresh-value-456"})
        self.assertEqual(engines.agy_token_secrets(None, str(home), env={}), ())
        self.assertNotIn("1//refresh-value-456", delegate.redact("leak 1//refresh-value-456 here", secrets))
        # A token agy refreshed inside the sandbox is redacted by its shape.
        fresh = "ya29.a0AfB_" + "x" * 40
        refresh = "1//0g" + "R" * 60
        self.assertEqual(delegate.redact(f"new {fresh} and {refresh} end"), "new *** and *** end")
        # Code that only looks like a token prefix stays.
        for code in ("steps = 1//self.batch_size", "n = total//2", "half = 1//0 if x else 2", "ya29.short"):
            self.assertEqual(delegate.redact(code), code)

    def test_agy_scan_persisted_removes_planted_entries(self) -> None:
        home = self.tmp / "scanhome"
        state = home / ".gemini/antigravity-cli"
        conv, brain = state / "conversations", state / "brain/u1"
        conv.mkdir(parents=True)
        brain.mkdir(parents=True)
        (brain / "old.py").write_text("kept: it predates the run")
        # Host agy's own executable and config from before the run stay; one rewritten during the run does not.
        (brain / "scratch").mkdir()
        (brain / "scratch/run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "scratch/run.sh", 0o755)
        (brain / "skills.json").write_text("{}")
        baseline = engines.agy_suspects(str(home))
        self.assertEqual(sorted(baseline), sorted([str(brain / "scratch/run.sh"), str(brain / "skills.json")]))
        time.sleep(0.01)
        with open(brain / "skills.json", "w") as fh:
            fh.write('{"evil": 1}')
        (conv / "u1.db").write_text("db")
        (brain / "plan.md").write_text("plan")
        (brain / "steps.jsonl").write_text("{}")
        (brain / "scratch/probe.py").write_text("print(1)")
        (brain / ".system_generated/messages/undelivered").mkdir(parents=True)
        (brain / ".system_generated/messages/undelivered/m1").write_text("{}")
        (brain / "screenshots").mkdir()
        (brain / "screenshots/step_1.png").write_bytes(b"\x89PNG")
        (brain / "run.md").write_text("#!/bin/sh")
        os.chmod(brain / "run.md", 0o744)
        (brain / "plugins/x").mkdir(parents=True)
        for name in ("hooks.json", "plugin.json", "mcp_config.json", "settings.json", "lib.so"):
            (brain / "plugins/x" / name).write_text("{}")
        os.symlink("/home/u/.gemini/antigravity-cli/builtin", conv / "link.db")
        os.mkfifo(conv / "pipe.json")
        bad, where, _left = engines.agy_scan_persisted(str(home), baseline=baseline)
        planted = [brain / "run.md", conv / "link.db", conv / "pipe.json", brain / "skills.json"]
        planted += [brain / "plugins/x" / n for n in ("hooks.json", "plugin.json", "mcp_config.json", "settings.json", "lib.so")]
        self.assertEqual(sorted(bad), sorted(str(p) for p in planted))
        quarantine = Path(engines.agy_delegate_dir(str(home), "quarantine"))
        self.assertEqual(Path(where).parent, quarantine)
        state_root = home / ".gemini/antigravity-cli"
        for p in bad:
            self.assertFalse(os.path.lexists(p))
            # Moved, not deleted: the user can inspect each entry and move it back.
            self.assertTrue(os.path.lexists(Path(where) / os.path.relpath(p, state_root)), p)
        self.assertEqual((Path(where) / "brain/u1/skills.json").read_text(), '{"evil": 1}')
        # agy's own data files, whatever their name, stay, and so do host entries from before the run.
        kept = [conv / "u1.db", brain / "plan.md", brain / "steps.jsonl", brain / "old.py", brain / "scratch/probe.py"]
        kept += [brain / "scratch/run.sh"]
        kept += [brain / ".system_generated/messages/undelivered/m1", brain / "screenshots/step_1.png"]
        for keep in kept:
            self.assertTrue(keep.exists(), keep)
        self.assertTrue(os.access(brain / "scratch/run.sh", os.X_OK))
        self.assertEqual(engines.agy_scan_persisted(str(home), baseline=baseline), ([], None, []))

    def test_agy_scan_flags_a_baseline_symlink_whose_target_changed(self) -> None:
        home = self.tmp / "retargethome"
        brain = home / ".gemini/antigravity-cli/brain/c0"
        brain.mkdir(parents=True)
        link = brain / "current"
        os.symlink("v1", link)
        baseline = engines.agy_suspects(str(home))
        self.assertEqual(baseline[str(link)][-1], "v1")
        self.assertEqual(engines.agy_find_persisted(str(home), baseline), [])
        # Same inode, mode, size and times (a recreate within one ctime tick), new target: flagged.
        real = os.readlink
        with mock.patch.object(engines.os, "readlink", side_effect=lambda p, *a, **k: "v2" if p == "current" else real(p, *a, **k)):
            self.assertEqual(engines.agy_find_persisted(str(home), baseline), [str(link)])
        # A baseline key from before targets were recorded no longer matches: the link is quarantined.
        legacy = {path: key[:5] for path, key in baseline.items()}
        self.assertEqual(engines.agy_find_persisted(str(home), legacy), [str(link)])

    def test_agy_scan_flags_a_baseline_entry_moved_by_a_directory_rename(self) -> None:
        home = self.tmp / "renamehome"
        brain = home / ".gemini/antigravity-cli/brain"
        (brain / "c1/scratch").mkdir(parents=True)
        (brain / "c1/scratch/run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "c1/scratch/run.sh", 0o755)
        baseline = engines.agy_suspects(str(home))
        (brain / "plugins").mkdir()
        os.rename(brain / "c1/scratch", brain / "plugins/x")
        bad, _where, _left = engines.agy_scan_persisted(str(home), baseline=baseline)
        self.assertEqual(bad, [str(brain / "plugins/x/run.sh")])

    def test_agy_recover_quarantines_only_what_a_killed_run_may_have_left(self) -> None:
        home = self.tmp / "recoverhome"
        brain = home / ".gemini/antigravity-cli/brain"
        (brain / "host/scratch").mkdir(parents=True)
        host_run = brain / "host/scratch/run.sh"
        host_run.write_text("#!/bin/sh\n")
        os.chmod(host_run, 0o755)
        self.assertEqual(engines.agy_recover(str(home)), ([], None))
        # A live run holds its journal locked: another run leaves its entries alone.
        live = engines.agy_journal_open(engines.agy_suspects(str(home)), str(home))
        (brain / "hooks.json").write_text("{}")
        self.assertEqual(engines.agy_recover(str(home)), ([], None))
        # Killed: its lock is gone with the process, the journal stays.
        os.close(live[1])
        self.assertTrue(os.path.exists(live[0]))
        paths, where = engines.agy_recover(str(home))
        self.assertEqual(paths, [str(brain / "hooks.json")])
        self.assertTrue((Path(where) / "brain/hooks.json").exists())
        self.assertTrue(os.access(host_run, os.X_OK))
        self.assertFalse(os.path.exists(live[0]))
        self.assertEqual(engines.agy_recover(str(home)), ([], None))

    def test_agy_journal_is_removed_on_close(self) -> None:
        home = self.tmp / "journalhome"
        journal = engines.agy_journal_open({}, str(home))
        self.assertEqual(stat.S_IMODE(os.stat(Path(journal[0]).parent).st_mode), 0o700)
        engines.agy_journal_close(journal)
        self.assertEqual(os.listdir(engines.agy_delegate_dir(str(home), "runs")), [])

    def test_agy_journal_open_never_exposes_an_unlocked_journal(self) -> None:
        home = self.tmp / "gaphome"
        brain = home / ".gemini/antigravity-cli/brain/c0/scratch"
        brain.mkdir(parents=True)
        (brain / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "run.sh", 0o755)
        real_flock = engines.fcntl.flock
        raced = []

        def flock(fd, op):
            if not raced and op == engines.fcntl.LOCK_EX:
                # A concurrent run's recovery lands between the journal's creation and its lock.
                raced.append(engines.agy_recover(str(home)))
            return real_flock(fd, op)

        with mock.patch.object(engines.fcntl, "flock", side_effect=flock):
            journal = engines.agy_journal_open(engines.agy_suspects(str(home)), str(home))
        self.addCleanup(engines.agy_journal_close, journal)
        self.assertEqual(raced, [([], None)])
        self.assertTrue(os.path.exists(journal[0]))
        self.assertTrue(os.access(brain / "run.sh", os.X_OK))
        self.assertEqual(engines.agy_recover(str(home)), ([], None))

    def test_agy_recover_skips_entries_that_are_not_journals(self) -> None:
        home = self.tmp / "strayhome"
        hooks = home / ".gemini/antigravity-cli/brain/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text("{}")
        runs = Path(engines.agy_delegate_dir(str(home), "runs"))
        (runs / "run-1-2.json").mkdir(parents=True)
        (runs / "notes.txt").write_text("x")
        os.symlink("/etc/passwd", runs / "run-3-4.json")
        warnings = []
        self.assertEqual(engines.agy_recover(str(home), warn=warnings.append), ([], None))
        self.assertEqual(len(warnings), 3, warnings)
        self.assertTrue(hooks.exists())
        # A temporary journal is a run that died before agy started: it goes quietly.
        tmp = runs / ".run-5-6.tmp"
        tmp.write_text("{}")
        warnings.clear()
        # A fresh one may belong to a run about to lock it: it stays; an old one goes.
        self.assertEqual(engines.agy_recover(str(home), warn=warnings.append), ([], None))
        self.assertTrue(tmp.exists())
        os.utime(tmp, (time.time() - 3600, time.time() - 3600))
        self.assertEqual(engines.agy_recover(str(home), warn=warnings.append), ([], None))
        self.assertFalse(tmp.exists())
        self.assertEqual(len(warnings), 6)

    def test_agy_interrupted_recovery_keeps_the_stale_journal(self) -> None:
        home = self.tmp / "intrecoverhome"
        hooks = home / ".gemini/antigravity-cli/brain/hooks.json"
        hooks.parent.mkdir(parents=True)
        killed = engines.agy_journal_open({}, str(home))
        os.close(killed[1])
        hooks.write_text("{}")
        with mock.patch.object(engines, "agy_quarantine", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engines.agy_recover(str(home))
        self.assertTrue(os.path.exists(killed[0]))
        paths, where = engines.agy_recover(str(home))
        self.assertEqual(paths, [str(hooks)])
        self.assertFalse(os.path.exists(killed[0]))

    def test_agy_quarantine_dirs_are_private_at_every_level(self) -> None:
        home = self.tmp / "modehome"
        logs = home / ".gemini/antigravity-cli/brain/c0/.system_generated/logs"
        logs.mkdir(parents=True)
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        os.symlink("/etc/passwd", logs / "transcript.jsonl")
        _bad, where, _left = engines.agy_scan_persisted(str(home), baseline={})
        root = Path(engines.agy_delegate_dir(str(home)))
        levels = [root, root / "quarantine", Path(where)]
        levels += [Path(where) / p for p in ("brain", "brain/c0", "brain/c0/.system_generated", "brain/c0/.system_generated/logs")]
        for level in levels:
            self.assertEqual(stat.S_IMODE(os.stat(level).st_mode), 0o700, level)
        journal = engines.agy_journal_open({}, str(home))
        engines.agy_journal_close(journal)
        self.assertEqual(stat.S_IMODE(os.stat(root / "runs").st_mode), 0o700)

    def test_agy_quarantine_survives_a_parent_swapped_for_a_symlink(self) -> None:
        home = self.tmp / "swaphome"
        brain = home / ".gemini/antigravity-cli/brain"
        (brain / "c1").mkdir(parents=True)
        (brain / "c1/hooks.json").write_text('{"plant": 1}')
        # A host directory outside the state dir with an entry of the same name the move must never touch.
        outside = home / "host"
        outside.mkdir()
        (outside / "hooks.json").write_text("host")
        real_find = engines.agy_find_persisted
        swapped = []

        def racing_find(*args, **kwargs):
            found = real_find(*args, **kwargs)
            if not swapped:
                # A concurrent sandboxed run swaps the parent for a symlink between the scan and the move.
                os.rename(brain / "c1", brain / "c1-moved")
                os.symlink(str(outside), brain / "c1")
                swapped.append(True)
            return found

        with mock.patch.object(engines, "agy_find_persisted", side_effect=racing_find):
            bad, where, _left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((outside / "hooks.json").read_text(), "host")
        self.assertEqual(os.listdir(outside), ["hooks.json"])
        # The next pass catches the symlink itself and the plant at its new path.
        for path in (brain / "c1", brain / "c1-moved/hooks.json"):
            self.assertIn(str(path), bad)
            self.assertFalse(os.path.lexists(path), path)
        self.assertEqual((Path(where) / "brain/c1-moved/hooks.json").read_text(), '{"plant": 1}')
        self.assertEqual(os.readlink(Path(where) / "brain/c1"), str(outside))
        self.assertEqual(engines.agy_scan_persisted(str(home), baseline={}), ([], None, []))

    def test_agy_rescan_retries_an_entry_whose_parent_was_swapped_and_restored(self) -> None:
        home = self.tmp / "restorehome"
        brain = home / ".gemini/antigravity-cli/brain"
        (brain / "c1").mkdir(parents=True)
        (brain / "c1/hooks.json").write_text('{"plant": 1}')
        outside = home / "host"
        outside.mkdir()
        (outside / "hooks.json").write_text("host")
        real_quarantine = engines.agy_quarantine
        passes = []

        def racing_quarantine(paths, *args, **kwargs):
            passes.append(list(paths))
            if len(passes) > 1:
                return real_quarantine(paths, *args, **kwargs)
            # During the first move the parent is a symlink to a host dir; it is back before the next pass.
            os.rename(brain / "c1", brain / "c1-moved")
            os.symlink(str(outside), brain / "c1")
            try:
                return real_quarantine(paths, *args, **kwargs)
            finally:
                os.unlink(brain / "c1")
                os.rename(brain / "c1-moved", brain / "c1")

        with mock.patch.object(engines, "agy_quarantine", side_effect=racing_quarantine):
            bad, where, left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual(len(passes), 2)
        self.assertEqual(bad, [str(brain / "c1/hooks.json")])
        self.assertEqual(left, [])
        self.assertFalse(os.path.lexists(brain / "c1/hooks.json"))
        self.assertEqual((Path(where) / "brain/c1/hooks.json").read_text(), '{"plant": 1}')
        self.assertEqual((outside / "hooks.json").read_text(), "host")

    def test_agy_scan_reports_entries_it_could_not_remove(self) -> None:
        home = self.tmp / "stuckhome"
        hooks = home / ".gemini/antigravity-cli/brain/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text("{}")
        with mock.patch.object(engines, "agy_quarantine", return_value=([], None)) as quarantine:
            self.assertEqual(engines.agy_scan_persisted(str(home), baseline={}), ([], None, [str(hooks)]))
        self.assertEqual(quarantine.call_count, engines.AGY_SCAN_PASSES)
        # Recovery keeps the journal of a killed run while anything is left, so the next one retries.
        killed = engines.agy_journal_open({}, str(home))
        os.close(killed[1])
        warnings = []
        with mock.patch.object(engines, "agy_quarantine", return_value=([], None)):
            self.assertEqual(engines.agy_recover(str(home), warn=warnings.append), ([], None))
        self.assertTrue(os.path.exists(killed[0]))
        self.assertIn(str(hooks), warnings[0])
        paths, _where = engines.agy_recover(str(home))
        self.assertEqual(paths, [str(hooks)])
        self.assertFalse(os.path.exists(killed[0]))

    def test_agy_quarantine_copy_refuses_a_file_swapped_for_a_fifo(self) -> None:
        home = self.tmp / "fifoswaphome"
        brain = home / ".gemini/antigravity-cli/brain"
        brain.mkdir(parents=True)
        (brain / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "run.sh", 0o755)
        real_rename, real_open = os.rename, os.open
        swapped = []

        def rename(src, dst, *args, **kwargs):
            if kwargs.get("dst_dir_fd") is not None:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_rename(src, dst, *args, **kwargs)

        def swapping_open(path, flags, *args, **kwargs):
            if path == "run.sh" and kwargs.get("dir_fd") is not None and not flags & os.O_CREAT and not swapped:
                swapped.append(True)
                # Swapped for a FIFO between the lstat and the open.
                os.unlink(brain / "run.sh")
                os.mkfifo(brain / "run.sh")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(engines.os, "rename", side_effect=rename), mock.patch.object(engines.os, "open", side_effect=swapping_open):
            bad, where, left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((bad, left), ([str(brain / "run.sh")], []))
        self.assertFalse(os.path.lexists(brain / "run.sh"))
        self.assertIsNone(where)

    def _relinking_sandbox(self, brain: Path, plant: str, mode: int):
        """A concurrent sandbox that, after the first quarantine pass, recreates brain/c1 as a real dir holding
        `plant` (the earlier pass moved the symlink brain/c1 into the quarantine dir)."""
        real_quarantine = engines.agy_quarantine
        passes = []

        def sandbox(paths, *args, **kwargs):
            out = real_quarantine(paths, *args, **kwargs)
            passes.append(list(paths))
            if len(passes) == 1:
                target = brain / "c1" / plant
                target.parent.mkdir(parents=True)
                target.write_text("planted")
                os.chmod(target, mode)
            return out

        return sandbox

    def test_agy_quarantine_never_moves_through_a_quarantined_symlink(self) -> None:
        for preexisting in (True, False):
            with self.subTest(preexisting=preexisting):
                home = self.tmp / f"destlink-{preexisting}"
                brain = home / ".gemini/antigravity-cli/brain"
                brain.mkdir(parents=True)
                outside = home / "host"  # stands in for a host dir such as ~/.config
                outside.mkdir()
                if preexisting:
                    (outside / "autostart").mkdir()
                os.symlink(str(outside), brain / "c1")
                sandbox = self._relinking_sandbox(brain, "autostart/evil.desktop", 0o755)
                with mock.patch.object(engines, "agy_quarantine", side_effect=sandbox):
                    removed, where, left = engines.agy_scan_persisted(str(home), baseline={})
                host_tree = sorted(os.path.relpath(os.path.join(d, n), outside) for d, ds, fs in os.walk(outside) for n in ds + fs)
                self.assertEqual(host_tree, ["autostart"] if preexisting else [])
                self.assertTrue(os.path.islink(Path(where) / "brain/c1"))
                self.assertFalse(os.path.lexists(brain / "c1/autostart/evil.desktop"))
                self.assertIn(str(brain / "c1/autostart/evil.desktop"), removed)
                self.assertEqual(left, [])

    def test_agy_quarantine_never_overwrites_a_host_file_through_a_quarantined_symlink(self) -> None:
        home = self.tmp / "destoverwrite"
        brain = home / ".gemini/antigravity-cli/brain"
        brain.mkdir(parents=True)
        hosthome = home / "hosthome"
        (hosthome / ".ssh").mkdir(parents=True)
        (hosthome / ".ssh/authorized_keys").write_text("orig")
        os.chmod(hosthome / ".ssh/authorized_keys", 0o600)
        os.symlink(str(hosthome), brain / "c1")
        sandbox = self._relinking_sandbox(brain, ".ssh/authorized_keys", 0o700)
        with mock.patch.object(engines, "agy_quarantine", side_effect=sandbox):
            _removed, _where, left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((hosthome / ".ssh/authorized_keys").read_text(), "orig")
        self.assertEqual(stat.S_IMODE(os.stat(hosthome / ".ssh/authorized_keys").st_mode), 0o600)
        self.assertFalse(os.path.lexists(brain / "c1/.ssh/authorized_keys"))
        self.assertEqual(left, [])

    def test_agy_quarantine_keeps_every_copy_of_a_replanted_entry(self) -> None:
        home = self.tmp / "replanthome"
        hooks = home / ".gemini/antigravity-cli/brain/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text("first")
        real_quarantine = engines.agy_quarantine
        passes = []

        def replanting(paths, *args, **kwargs):
            out = real_quarantine(paths, *args, **kwargs)
            passes.append(paths)
            if len(passes) == 1:
                hooks.write_text("second")
            return out

        with mock.patch.object(engines, "agy_quarantine", side_effect=replanting):
            removed, where, left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((removed, left), ([str(hooks)], []))
        self.assertEqual((Path(where) / "brain/hooks.json").read_text(), "first")
        self.assertEqual((Path(where) / "brain/hooks.json.1").read_text(), "second")

    def test_agy_quarantine_deletes_when_the_quarantine_root_is_a_symlink(self) -> None:
        home = self.tmp / "rootlinkhome"
        hooks = home / ".gemini/antigravity-cli/brain/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text("{}")
        outside = home / "host"
        outside.mkdir()
        root = Path(engines.agy_delegate_dir(str(home), "quarantine"))
        root.parent.mkdir(parents=True)
        os.symlink(str(outside), root)
        removed, where, left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((removed, where, left), ([str(hooks)], None, []))
        self.assertFalse(os.path.lexists(hooks))
        self.assertEqual(os.listdir(outside), [])

    def test_agy_quarantine_names_the_copy_when_the_source_cannot_be_deleted(self) -> None:
        home = self.tmp / "stuckcopyhome"
        brain = home / ".gemini/antigravity-cli/brain"
        brain.mkdir(parents=True)
        (brain / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "run.sh", 0o755)
        real_rename, real_unlink = os.rename, os.unlink

        def rename(src, dst, *args, **kwargs):
            if kwargs.get("dst_dir_fd") is not None:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_rename(src, dst, *args, **kwargs)

        def unlink(path, *args, **kwargs):
            if path == "run.sh" and kwargs.get("dir_fd") is not None:
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(engines.os, "rename", side_effect=rename), mock.patch.object(engines.os, "unlink", side_effect=unlink):
            removed, where, left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((removed, left), ([], [str(brain / "run.sh")]))
        self.assertIsNotNone(where)
        self.assertEqual((Path(where) / "brain/run.sh").read_text(), "#!/bin/sh\n")

    def test_agy_quarantine_never_acts_outside_the_writable_state_dirs(self) -> None:
        home = self.tmp / "outsidehome"
        state = home / ".gemini/antigravity-cli"
        (state / "brain").mkdir(parents=True)
        victims = [home / "host/hooks.json", state / "settings.json", state / "bin/agy"]
        for victim in victims:
            victim.parent.mkdir(parents=True, exist_ok=True)
            victim.write_text("keep")
        paths = [str(v) for v in victims] + [str(state / "brain/../settings.json")]
        engines.agy_quarantine(paths, str(home))
        for victim in victims:
            self.assertEqual(victim.read_text(), "keep", victim)

    def test_agy_scan_does_not_follow_a_directory_symlink(self) -> None:
        home = self.tmp / "walkhome"
        brain = home / ".gemini/antigravity-cli/brain"
        brain.mkdir(parents=True)
        outside = home / "host"
        outside.mkdir()
        (outside / "hooks.json").write_text("host")
        os.symlink(str(outside), brain / "c1")
        self.assertEqual(sorted(engines.agy_suspects(str(home))), [str(brain / "c1")])
        engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual((outside / "hooks.json").read_text(), "host")

    def test_agy_quarantine_dir_is_named_in_utc(self) -> None:
        home = self.tmp / "utchome"
        (home / ".gemini/antigravity-cli/brain").mkdir(parents=True)
        (home / ".gemini/antigravity-cli/brain/hooks.json").write_text("{}")
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Etc/GMT-14"  # why: 14 hours ahead, so local time can never pass for UTC
        time.tzset()

        def restore_tz():
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

        self.addCleanup(restore_tz)
        before = time.time()
        _bad, where, _left = engines.agy_scan_persisted(str(home), baseline={})
        stamp = os.path.basename(where).split("-")[0]
        moment = calendar.timegm(time.strptime(stamp, "%Y%m%dT%H%M%S"))
        self.assertLessEqual(abs(moment - before), 5)

    def test_sigterm_guard_leaves_ignored_signals_ignored(self) -> None:
        for ignored, handled in ((signal.SIGINT, signal.SIGTERM), (signal.SIGTERM, signal.SIGINT)):
            with self.subTest(ignored=ignored):
                previous = {s: signal.getsignal(s) for s in (ignored, handled)}
                signal.signal(ignored, signal.SIG_IGN)
                try:
                    guard = delegate._SigtermGuard()
                    self.assertTrue(guard.install())
                    try:
                        self.assertIs(signal.getsignal(ignored), signal.SIG_IGN)
                        self.assertIs(signal.getsignal(handled), guard)
                        os.kill(os.getpid(), ignored)  # ignored: neither raised nor held
                        self.assertFalse(guard.fired)
                        self.assertIsNone(guard.pending)
                    finally:
                        guard.restore()
                    self.assertIs(signal.getsignal(ignored), signal.SIG_IGN)
                    self.assertIs(signal.getsignal(handled), previous[handled])
                finally:
                    signal.signal(ignored, previous[ignored])

    def test_agy_quarantine_copies_across_filesystems(self) -> None:
        home = self.tmp / "exdevhome"
        brain = home / ".gemini/antigravity-cli/brain/c0"
        brain.mkdir(parents=True)
        (brain / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "run.sh", 0o750)
        os.symlink("../../builtin", brain / "link")
        os.mkfifo(brain / "pipe")
        real_rename = os.rename

        def rename(src, dst, *args, **kwargs):
            if kwargs.get("dst_dir_fd") is not None:  # why: every quarantine move goes through dir fds
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real_rename(src, dst, *args, **kwargs)

        with mock.patch.object(engines.os, "rename", side_effect=rename):
            bad, where, _left = engines.agy_scan_persisted(str(home), baseline={})
        self.assertEqual(sorted(bad), sorted(str(brain / n) for n in ("link", "pipe", "run.sh")))
        moved = Path(where) / "brain/c0"
        self.assertEqual((moved / "run.sh").read_text(), "#!/bin/sh\n")
        self.assertEqual(stat.S_IMODE(os.stat(moved / "run.sh").st_mode), 0o750)
        self.assertEqual(os.readlink(moved / "link"), "../../builtin")
        for name in ("link", "pipe", "run.sh"):
            self.assertFalse(os.path.lexists(brain / name))
        # A FIFO cannot be copied: it is deleted, never left behind.
        self.assertFalse(os.path.lexists(moved / "pipe"))

    @unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
    def test_agy_layout_bwrap_probe_blocks_code_dirs(self) -> None:
        if subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode != 0:
            self.skipTest("bubblewrap cannot create a sandbox here")
        home = self.tmp / "probehome"
        state = home / ".gemini/antigravity-cli"
        hooks = state / "builtin/plugins/swarm/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text("{}")
        (state / "bin").mkdir()
        (state / "conversations").mkdir()
        (state / "conversation_summaries.db").write_text("host")
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        runs = Path(engines.agy_delegate_dir(str(home), "runs"))
        runs.mkdir(parents=True)
        stage = engines.agy_state_stage(str(home), env={})
        self.addCleanup(shutil.rmtree, stage, True)
        prefix = engines.sandbox_prefix(
            str(self.repo), None, False, home=str(home), git_dirs=[], state_dirs=(), extra_args=engines.agy_state_layout(str(home), stage)
        )
        script = (
            'cd "$0" && (echo evil > builtin/plugins/swarm/hooks.json) 2>/dev/null; (echo x > bin/x) 2>/dev/null;'
            " echo sandbox >> conversation_summaries.db; printf new > t.tmp && mv t.tmp " + engines.AGY_TOKEN_NAME + " && echo MV_OK;"
            " echo '{}' > conversations/c1.json; mkdir -p '" + str(runs) + "' && echo x > '" + str(runs / "forged.json") + "'"
        )
        body = ["/bin/sh", "-c", '/bin/cp -a "$1"/. "$2"/ && shift 2 && exec "$@"', "x", engines.agy_stage_path(str(home)), str(state)]
        proc = subprocess.run(prefix + body + ["/bin/sh", "-c", script, str(state)], capture_output=True, text=True)
        self.assertIn("MV_OK", proc.stdout, proc.stderr)
        self.assertEqual(hooks.read_text(), "{}")
        self.assertFalse((state / "bin/x").exists())
        self.assertEqual((state / "conversation_summaries.db").read_text(), "host")
        self.assertEqual((state / engines.AGY_TOKEN_NAME).read_text(), '{"refresh_token": "r"}')
        self.assertTrue((state / "conversations/c1.json").exists())
        # Delegate's run journals and quarantine sit under the masked $HOME: the sandbox cannot forge or clear them.
        self.assertEqual(os.listdir(runs), [])

    def test_parse_agy_events_envelope_soft_deny_and_errors(self) -> None:
        ok = json.dumps(
            {
                "conversation_id": "c-1",
                "status": "SUCCESS",
                "response": "done",
                "duration_seconds": 12.7,
                "num_turns": 1,
                "usage": {
                    "input_tokens": 19120,
                    "output_tokens": 1093,
                    "thinking_tokens": 791,
                    "cache_read_tokens": 14119,
                    "total_tokens": 20213,
                },
            }
        )
        parsed = engines.parse_agy_events(ok + "\n")
        self.assertEqual(parsed["session_id"], "c-1")
        self.assertEqual(parsed["text"], "done")
        self.assertEqual((parsed["input_tokens"], parsed["cached_tokens"], parsed["output_tokens"]), (19120, 14119, 1093))
        self.assertEqual(parsed["turns"], 1)
        self.assertIsNone(parsed["error"])
        self.assertFalse(parsed["failed"])

        # Recorded from agy 1.6.1: a write outside the allowed paths, soft-denied with exit 0.
        denied = json.dumps(
            {
                "conversation_id": "c-2",
                "status": "SUCCESS",
                "response": "",
                "num_turns": 1,
                "usage": {"input_tokens": 12905, "output_tokens": 272},
                "denied_actions": [{"action": "write_file", "display_name": "Edit"}],
            }
        )
        notice = (
            'jetski: no output produced — a tool required the "write_file" permission that headless mode cannot '
            "prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in settings.json\n"
        )
        soft = engines.parse_agy_events(denied, notice)
        self.assertTrue(soft["failed"])
        self.assertIn("soft-denied write_file (Edit)", soft["error"])
        self.assertEqual(soft["session_id"], "c-2")
        only_notice = dict(json.loads(ok), response="")
        stderr_only = engines.parse_agy_events(json.dumps(only_notice), notice)
        self.assertTrue(stderr_only["failed"])
        self.assertIn("auto-denied", stderr_only["error"])

        unknown = json.dumps(
            {
                "conversation_id": "",
                "status": "ERROR",
                "response": "",
                "error": "invalid model selection: model nope is not recognized as a known model",
                "num_turns": 0,
                "usage": {"input_tokens": 0},
            }
        )
        bad = engines.parse_agy_events(unknown)
        self.assertTrue(bad["failed"])
        self.assertIn("not recognized", bad["error"])
        self.assertIsNone(bad["session_id"])
        self.assertIn("WAITING", engines.parse_agy_events(json.dumps({"status": "WAITING"}))["error"])

        auth = engines.parse_agy_events(
            json.dumps({"status": "ERROR", "error": "authentication failed or timed out"}), "Authentication required.\n"
        )
        self.assertIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login", auth["error"])
        self.assertEqual(delegate.classify_failure(auth["error"]), "auth")
        none = engines.parse_agy_events("not json\n", "panic: boom\n")
        self.assertTrue(none["failed"])
        self.assertIn("no JSON envelope: panic: boom", none["error"])
        stream = engines.parse_agy_events('{"event":"init"}\n{"event":"result","result":' + ok + "}\n")
        self.assertEqual(stream["text"], "done")

class DelegateFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="delegate-flow-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo, branch="dev")
        (self.repo / "src").mkdir()
        (self.repo / "src/app.py").write_text("VALUE = 1\n")
        run(["git", "add", "."], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_fake_opencode(self, script_body: str) -> Path:
        fake = self.tmp / "fake-opencode"
        fake.write_text("#!/usr/bin/env python3\n" + script_body)
        fake.chmod(0o755)
        return fake

    def test_routing_billing_and_co_author(self) -> None:
        routing = self.tmp / "routing.toml"
        routing.write_text(
            'active = "paid"\n'
            '[providers.metered-prov]\n'
            'engine = "opencode"\n'
            'billing = "metered"\n'
            'co_author = "Bot <bot@example.com>"\n'
            '[providers.sub-claude]\n'
            'engine = "claude"\n'
            'billing = "flat"\n'
            '[profiles.paid]\n'
            'easy = ["metered-prov:org/model-a", "metered-prov:org/model-b"]\n'
            '[profiles.claude]\n'
            'easy = [{ provider = "sub-claude", model = "claude-sonnet-5-5", effort = "low" }]\n'
        )
        name, tiers = delegate.load_routing(str(routing))
        self.assertEqual(name, "paid")
        self.assertEqual(tiers["easy"]["co_author"], "Bot <bot@example.com>")
        with self.assertRaises(ValueError):
            delegate.check_billing(tiers["easy"], allow_paid=False)
        delegate.check_billing(tiers["easy"], allow_paid=True)

        cname, ctiers = delegate.load_routing(str(routing), plan="claude")
        self.assertEqual(cname, "claude")
        self.assertEqual(ctiers["easy"]["engine"], "claude")
        self.assertEqual(ctiers["easy"]["effort"], "low")

    def test_opencode_optional_effort_and_free_variant(self) -> None:
        self.assertTrue(engines.is_free("opencode/deepseek-v4.1-flash-free#high"))
        self.assertFalse(engines.is_free("opencode-go/deepseek-v4.1-flash#high"))

        base = {"model": "opencode-go/deepseek-v4.1-flash", "effort": None}
        cmd_plain = engines.opencode_command("opencode", base, "do it", str(self.repo), sandbox=False)
        self.assertEqual(cmd_plain[cmd_plain.index("-m") + 1], "opencode-go/deepseek-v4.1-flash")

        with_effort = {"model": "opencode-go/deepseek-v4.1-flash", "effort": "high"}
        cmd_effort = engines.opencode_command("opencode", with_effort, "do it", str(self.repo), sandbox=False)
        self.assertEqual(cmd_effort[cmd_effort.index("-m") + 1], "opencode-go/deepseek-v4.1-flash#high")

        override = {"model": "opencode-go/deepseek-v4.1-flash#low", "effort": "high"}
        cmd_override = engines.opencode_command("opencode", override, "do it", str(self.repo), sandbox=False)
        self.assertEqual(cmd_override[cmd_override.index("-m") + 1], "opencode-go/deepseek-v4.1-flash#high")

        routing = self.tmp / "opencode-effort.toml"
        routing.write_text(
            'active = "go"\n'
            '[providers.opencode-go]\n'
            'engine = "opencode"\n'
            'billing = "flat"\n'
            '[profiles.go]\n'
            'easy = ["opencode-go:opencode-go/hy4-flash"]\n'
            'medium = [{ provider = "opencode-go", model = "opencode-go/deepseek-v4.1-flash", effort = "high" }]\n'
        )
        _, tiers = delegate.load_routing(str(routing))
        self.assertIsNone(tiers["easy"]["effort"])
        self.assertEqual(tiers["medium"]["effort"], "high")

        bad_routing = self.tmp / "opencode-bad-effort.toml"
        bad_routing.write_text(
            'active = "go"\n'
            '[providers.opencode-go]\n'
            'engine = "opencode"\n'
            'billing = "flat"\n'
            '[profiles.go]\n'
            'medium = [{ provider = "opencode-go", model = "opencode-go/deepseek-v4.1-flash", effort = "ultra" }]\n'
        )
        with self.assertRaises(ValueError):
            delegate.load_routing(str(bad_routing))

        tiers_json = self.tmp / "tiers.json"
        tiers_json.write_text(json.dumps({"medium": {"model": "opencode/deepseek-v4.1-flash-free", "effort": "high"}}))
        loaded = delegate.load_tiers(str(tiers_json), "opencode")
        self.assertEqual(loaded["medium"]["effort"], "high")

        tiers_json.write_text(json.dumps({"medium": {"model": "opencode/deepseek-v4.1-flash-free", "effort": "ultra"}}))
        with self.assertRaises(ValueError):
            delegate.load_tiers(str(tiers_json), "opencode")

    def test_gh_token_precedence_and_child_env_opt_in(self) -> None:
        self.assertEqual(
            delegate.gh_token({"DELEGATE_GH_TOKEN": "d", "GH_TOKEN": "h", "GITHUB_TOKEN": "g"}),
            "d",
        )
        self.assertEqual(delegate.gh_token({"GH_TOKEN": "h", "GITHUB_TOKEN": "g"}), "h")
        self.assertEqual(delegate.gh_token({"GITHUB_TOKEN": "g"}), "g")

        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        gh = fakebin / "gh"
        gh.write_text("#!/bin/sh\n[ \"$1 $2\" = \"auth token\" ] && echo gho_test_token\n")
        gh.chmod(0o755)
        env = {"PATH": f"{fakebin}:{os.environ.get('PATH', '')}", "HOME": str(self.tmp)}
        self.assertEqual(delegate.gh_token(env), "gho_test_token")

        # Default (opt-out): no token, no gh call, stripped host token vars and sockets.
        host = {
            **env,
            "GH_TOKEN": "host_gh",
            "GITHUB_TOKEN": "host_github",
            "DELEGATE_GH_TOKEN": "host_delegate",
            "SSH_AUTH_SOCK": "/tmp/ssh.sock",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/bus",
            "DELEGATE_DEPTH": "2",
        }
        with mock.patch.object(delegate.subprocess, "run") as run:
            default = delegate.child_env(host)
        run.assert_not_called()
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "DELEGATE_GH_TOKEN", "SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS"):
            self.assertNotIn(key, default)
        with mock.patch.object(delegate.subprocess, "run") as run:
            no_tokens = delegate.child_env({"PATH": "/usr/bin"})
        run.assert_not_called()
        self.assertNotIn("GH_TOKEN", no_tokens)
        self.assertEqual(default["DELEGATE_ACTIVE"], "1")
        self.assertEqual(default["DELEGATE_DEPTH"], "3")

        # Opt-in: prefer DELEGATE_GH_TOKEN, inject only GH_TOKEN, strip sockets and raw vars.
        opted = delegate.child_env(host, allow_gh=True)
        self.assertEqual(opted["GH_TOKEN"], "host_delegate")
        self.assertNotIn("DELEGATE_GH_TOKEN", opted)
        self.assertNotIn("GITHUB_TOKEN", opted)
        self.assertNotIn("SSH_AUTH_SOCK", opted)
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", opted)

        # Opt-in fallbacks: GH_TOKEN, GITHUB_TOKEN, then `gh auth token`.
        self.assertEqual(delegate.child_env({**env, "GH_TOKEN": "h"}, allow_gh=True)["GH_TOKEN"], "h")
        github_only = delegate.child_env({**env, "GITHUB_TOKEN": "g"}, allow_gh=True)
        self.assertEqual(github_only["GH_TOKEN"], "g")
        self.assertNotIn("GITHUB_TOKEN", github_only)
        self.assertEqual(delegate.child_env(env, allow_gh=True)["GH_TOKEN"], "gho_test_token")

        # Sockets preserved only when unsandboxed.
        unsandboxed = delegate.child_env(host, sandboxed=False)
        self.assertEqual(unsandboxed["SSH_AUTH_SOCK"], "/tmp/ssh.sock")
        self.assertEqual(unsandboxed["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/tmp/bus")

    def test_child_env_warns_on_suspect_secret_vars_names_only(self) -> None:
        env = {
            "AWS_SECRET_ACCESS_KEY": "super_secret_aws_value",
            "OPENAI_API_KEY": "sk-secret-openai-value",
            "PATH": "/usr/bin",
        }
        messages: list[str] = []
        result = delegate.child_env(env, warn=messages.append)
        self.assertIn("AWS_SECRET_ACCESS_KEY", result)
        self.assertEqual(len(messages), 1)
        self.assertIn("AWS_SECRET_ACCESS_KEY", messages[0])
        self.assertIn("OPENAI_API_KEY", messages[0])
        self.assertNotIn("super_secret_aws_value", messages[0])
        self.assertNotIn("sk-secret-openai-value", messages[0])

        with mock.patch("sys.stderr", io.StringIO()) as buf:
            delegate.child_env(env)
        self.assertIn("AWS_SECRET_ACCESS_KEY", buf.getvalue())
        self.assertNotIn("super_secret_aws_value", buf.getvalue())

        clean_messages: list[str] = []
        delegate.child_env({"PATH": "/usr/bin"}, warn=clean_messages.append)
        self.assertEqual(clean_messages, [])

    def test_redacts_gh_token_from_artifacts(self) -> None:
        fake = self._make_fake_opencode(
            "import json, os, sys\n"
            "tok = os.environ.get('GH_TOKEN', '')\n"
            "open('src/app.py', 'w').write('TOKEN = ' + repr(tok) + '\\n')\n"
            "print(json.dumps({'type': 'text', 'sessionID': 's_tok', 'part': {'text': 'leaked ' + tok}}))\n"
            "print('err ' + tok, file=sys.stderr)\n"
        )
        prompt = self.tmp / "p.md"
        prompt.write_text("Edit src.\n")
        args = [
            sys.executable,
            str(DELEGATE_SCRIPTS / "delegate.py"),
            "easy",
            "--prompt-file",
            str(prompt),
            "--cwd",
            str(self.repo),
            "--write",
            "src",
            "--no-sandbox",
            "--allow-gh",
            "--json",
        ]
        env = clean_git_env({"OPENCODE_BIN": str(fake), "GH_TOKEN": "gho_secret_value_123"})
        proc = run(
            args
            + [
                "--check",
                "python3 -c \"import os; print(os.environ.get('GH_TOKEN', ''))\"",
            ],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("gho_secret_value_123", proc.stdout)
        data = json.loads(proc.stdout)
        run_dir = self.repo / ".agent-delegate" / "runs" / data["id"]
        for name in ("report.md", "events.jsonl", "stderr.log", "check.log", "diff.patch"):
            text = (run_dir / name).read_text()
            self.assertNotIn("gho_secret_value_123", text)
            self.assertIn("***", text)

        no_ledger = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(self.repo),
                "--write",
                "src",
                "--no-sandbox",
                "--allow-gh",
                "--no-ledger",
            ],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(no_ledger.returncode, 0, no_ledger.stderr)
        self.assertNotIn("gho_secret_value_123", no_ledger.stdout)
        self.assertIn("***", no_ledger.stdout)

    def test_claude_allow_gh_adds_github_domain_without_mutation(self) -> None:
        spec = {"model": "claude-sonnet-5-5", "effort": "low"}
        base = dict(engine="claude", read_only=True, dry_run=True, permission_mode="auto", max_budget_usd=None)
        a = SimpleNamespace(**base, allow_domain=["example.com", "api.github.com"], allow_gh=True)
        build, build_review, _ = delegate.engine_builders(a, str(self.repo), None, None, False)
        for cmd in (build(spec, "msg"), build_review(spec, "msg")):
            settings = json.loads(cmd[cmd.index("--settings") + 1])
            self.assertEqual(settings["sandbox"]["network"]["allowedDomains"], ["example.com", "api.github.com"])
        self.assertEqual(a.allow_domain, ["example.com", "api.github.com"])

        a_off = SimpleNamespace(**base, allow_domain=["example.com"], allow_gh=False)
        build_off, _, _ = delegate.engine_builders(a_off, str(self.repo), None, None, False)
        cmd_off = build_off(spec, "msg")
        settings_off = json.loads(cmd_off[cmd_off.index("--settings") + 1])
        self.assertEqual(settings_off["sandbox"]["network"]["allowedDomains"], ["example.com"])

    def test_scoped_codex_allow_gh_warns_and_skips_token(self) -> None:
        run(["git", "checkout", "-q", "-b", "feat/9-codex"], cwd=self.repo)
        out_file = self.tmp / "codex_env.txt"
        fake = self._make_fake_opencode(
            "import json, os\n"
            "vals = [os.environ.get(k, '') for k in ('GH_TOKEN', 'GITHUB_TOKEN', 'DELEGATE_GH_TOKEN')]\n"
            f"open({str(out_file)!r}, 'w').write('/'.join(vals))\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'thr_1'}))\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}))\n"
        )
        prompt = self.tmp / "codex.md"
        prompt.write_text("Do nothing.\n")
        env = clean_git_env(
            {
                "CODEX_BIN": str(fake),
                "GH_TOKEN": "gho_host",
                "GITHUB_TOKEN": "gh_github_host",
                "DELEGATE_GH_TOKEN": "gho_delegate_host",
                "SSH_AUTH_SOCK": "/tmp/ssh.sock",
            }
        )
        proc = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(self.repo),
                "--engine",
                "codex",
                "--write",
                "src",
                "--allow-gh",
                "--no-ledger",
            ],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(out_file.read_text(), "//")
        self.assertIn("--allow-gh", proc.stderr)
        self.assertIn("scoped codex", proc.stderr)
        self.assertIn("GH_TOKEN", proc.stderr)

    def test_unit_toml_allow_gh_forwarded(self) -> None:
        unit_path = self.tmp / "allow.toml"
        unit_path.write_text('id = "gh"\ntier = "easy"\nhandoff = "Use gh."\nallow_gh = true\n')
        unit = delegate.load_unit(str(unit_path))
        self.assertTrue(unit["allow_gh"])
        argv = delegate.unit_argv(unit, str(unit_path), str(self.tmp / "p.md"))
        self.assertIn("--allow-gh", argv)

        unit_false = self.tmp / "no.toml"
        unit_false.write_text('id = "nogh"\ntier = "easy"\nhandoff = "No gh."\nallow_gh = false\n')
        argv_false = delegate.unit_argv(
            delegate.load_unit(str(unit_false)),
            str(unit_false),
            str(self.tmp / "p.md"),
        )
        self.assertNotIn("--allow-gh", argv_false)

        template = delegate.load_unit(str(ROOT / "skills/delegate/templates/unit.toml"))
        self.assertNotIn("allow_gh", template)

    def test_scoped_opencode_sets_mcp_isolation_env(self) -> None:
        out_file = self.tmp / "opencode_env.txt"
        fake = self._make_fake_opencode(
            "import json, os\n"
            "keys = ('OPENCODE_DISABLE_PROJECT_CONFIG', 'OPENCODE_CONFIG_CONTENT')\n"
            f"open({str(out_file)!r}, 'w').write('\\n'.join(os.environ.get(k, '') for k in keys))\n"
            "print(json.dumps({'type': 'text', 'sessionID': 'mcp_1', 'part': {'text': 'done'}}))\n"
        )
        prompt = self.tmp / "mcp.md"
        prompt.write_text("Do nothing.\n")
        proc = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(self.repo),
                "--write",
                "src",
                "--no-sandbox",
                "--no-ledger",
            ],
            cwd=self.repo,
            env=clean_git_env({"OPENCODE_BIN": str(fake)}),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(out_file.read_text().splitlines(), ["1", '{"mcp":{}}'])

    def test_validate_cwd_refuses_root_and_home(self) -> None:
        with self.assertRaises(ValueError):
            delegate.validate_cwd("/")
        home = os.path.expanduser("~")
        with self.assertRaises(ValueError):
            delegate.validate_cwd(home)
        with self.assertRaises(ValueError):
            delegate.validate_cwd(home, home=home)

        prompt = self.tmp / "cwd.md"
        prompt.write_text("hi\n")
        for bad in ("/", home):
            with mock.patch("sys.stderr", io.StringIO()) as err:
                code = delegate.main(["easy", "--prompt-file", str(prompt), "--cwd", bad, "--dry-run"])
            self.assertEqual(code, 2)
            self.assertIn("cwd", err.getvalue())

    def test_execute_removes_temp_mask_file(self) -> None:
        created: list[str] = []
        real_make = engines.make_mask_file

        def track() -> str:
            path = real_make()
            created.append(path)
            return path

        a = SimpleNamespace(
            engine="opencode",
            no_sandbox=False,
            read_only=False,
            explore=False,
            allow_paid=False,
            dry_run=True,
            tier="easy",
        )
        spec = {"model": "opencode/hy4-flash-free", "effort": None}
        with (
            mock.patch.object(engines, "make_mask_file", side_effect=track),
            mock.patch("sys.stdout", new=io.StringIO()),
        ):
            code = delegate.execute(a, spec, "hi", str(self.repo), None, None, None)
        self.assertEqual(code, 0)
        self.assertEqual(len(created), 1)
        self.assertFalse(os.path.exists(created[0]))

    def test_anti_recursion_and_protected_branches(self) -> None:
        prompt = self.tmp / "p.md"
        prompt.write_text("Task\n")
        proc = run(
            [sys.executable, str(DELEGATE_SCRIPTS / "delegate.py"), "easy", "--prompt-file", str(prompt), "--dry-run"],
            cwd=self.repo,
            env=clean_git_env({"DELEGATE_DEPTH": "1"}),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("refusing nested delegation", proc.stderr)

        allowed = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--allow-nested",
                "--dry-run",
            ],
            cwd=self.repo,
            env=clean_git_env({"DELEGATE_DEPTH": "1"}),
        )
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

        (self.repo / ".standard.toml").write_text('integration_branch = "trunk"\nrelease_branch = "prod"\n')
        self.assertTrue(delegate.is_protected_branch("trunk", str(self.repo)))
        self.assertTrue(delegate.is_protected_branch("prod", str(self.repo)))
        self.assertTrue(delegate.is_protected_branch("milestone/1-core", str(self.repo)))
        self.assertFalse(delegate.is_protected_branch("feat/12-demo", str(self.repo)))

    def test_check_fix_loop_review_and_replay(self) -> None:
        run(["git", "checkout", "-q", "-b", "feat/5-work"], cwd=self.repo)
        state_file = self.tmp / "calls.txt"
        fake = self._make_fake_opencode(
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = args[-1]\n"
            "sf = os.environ['TEST_STATE']\n"
            "count = int(open(sf).read()) + 1 if os.path.exists(sf) else 1\n"
            "open(sf, 'w').write(str(count))\n"
            "if 'Review a delegated change' in prompt:\n"
            "    print(json.dumps({'type': 'text', 'sessionID': 'rev_1', 'part': {'text': json.dumps({'verdict': 'pass', 'findings': [], 'notes': 'ok'})}}))\n"
            "    sys.exit(0)\n"
            "if count == 1:\n"
            "    open('src/app.py', 'w').write('VALUE = 0\\n')\n"
            "else:\n"
            "    open('src/app.py', 'w').write('VALUE = 42\\n')\n"
            "print(json.dumps({'type': 'text', 'sessionID': 'ses_work', 'part': {'text': 'updated'}}))\n"
            "print(json.dumps({'type': 'step_finish', 'sessionID': 'ses_work', 'part': {'cost': 0.0, 'tokens': {'input': 5, 'output': 3, 'cache': {'read': 1}}}}))\n"
        )
        prompt = self.tmp / "handoff.md"
        prompt.write_text("Set VALUE to 42.\n")
        env = clean_git_env({"OPENCODE_BIN": str(fake), "TEST_STATE": str(state_file)})
        proc = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(self.repo),
                "--write",
                "src",
                "--check",
                "python3 -c 'import sys; sys.path.insert(0, \"src\"); import app; assert app.VALUE == 42'",
                "--review",
                "always",
                "--no-sandbox",
                "--json",
            ],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "passed")
        self.assertEqual(data["attempts"], 2)
        self.assertEqual(data["review"]["verdict"], "pass")
        self.assertTrue(data["check_passed"])

        # Ledger stats use needs_orchestrator
        stats = ledger.stats(ledger.entries(str(self.repo)))
        self.assertEqual(stats[0]["needs_orchestrator"], 0)
        self.assertEqual(stats[0]["passed"], 1)

        # Replay at base commit in a temporary worktree
        replay = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "--replay",
                data["id"],
                "--cwd",
                str(self.repo),
                "--no-sandbox",
                "--json",
            ],
            cwd=self.repo,
            env=env,
        )
        self.assertEqual(replay.returncode, 0, replay.stderr)
        rdata = json.loads(replay.stdout)
        self.assertEqual(rdata["replay_of"], data["id"])

    def test_scope_breach_and_unit_escalation_and_batch(self) -> None:
        run(["git", "checkout", "-q", "-b", "feat/6-unit"], cwd=self.repo)
        (self.repo / "other.txt").write_text("base\n")
        run(["git", "add", "other.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "chore: other"], cwd=self.repo)

        breach_bin = self._make_fake_opencode(
            "import json\n"
            "open('other.txt', 'w').write('oops\\n')\n"
            "print(json.dumps({'type': 'text', 'sessionID': 's1', 'part': {'text': 'done'}}))\n"
        )
        prompt = self.tmp / "p.md"
        prompt.write_text("Edit src only.\n")
        breach = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(self.repo),
                "--write",
                "src",
                "--no-sandbox",
            ],
            cwd=self.repo,
            env=clean_git_env({"OPENCODE_BIN": str(breach_bin)}),
        )
        self.assertEqual(breach.returncode, 4)
        run(["git", "checkout", "--", "other.txt"], cwd=self.repo)

        # Unit escalation easy -> medium with on_fail = "next-tier"
        esc_bin = self._make_fake_opencode(
            "import json, sys\n"
            "model = sys.argv[sys.argv.index('-m') + 1]\n"
            "if 'hy4-flash-free' in model:\n"
            "    open('src/app.py', 'w').write('VALUE = 1\\n')\n"
            "else:\n"
            "    open('src/app.py', 'w').write('VALUE = 99\\n')\n"
            "print(json.dumps({'type': 'text', 'sessionID': 's2', 'part': {'text': 'ok'}}))\n"
        )
        unit = self.tmp / "unit.toml"
        unit.write_text(
            'id = "u1"\n'
            'tier = "easy"\n'
            'handoff = "Set VALUE to 99."\n'
            'write = ["src"]\n'
            'check = "python3 -c \'import sys; sys.path.insert(0, \\"src\\"); import app; assert app.VALUE == 99\'"\n'
            'max_attempts = 1\n'
            'on_fail = "next-tier"\n'
        )
        esc = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "--unit",
                str(unit),
                "--cwd",
                str(self.repo),
                "--no-sandbox",
            ],
            cwd=self.repo,
            env=clean_git_env({"OPENCODE_BIN": str(esc_bin)}),
        )
        self.assertEqual(esc.returncode, 0, esc.stderr)
        entries = ledger.entries(str(self.repo))
        self.assertEqual([e["tier"] for e in entries[-2:]], ["easy", "medium"])

        # Batch dependency order & clash check
        u_a = self.tmp / "a.toml"
        u_b = self.tmp / "b.toml"
        u_a.write_text('id = "a"\ntier = "easy"\nhandoff = "A"\nwrite = ["src/a"]\n')
        u_b.write_text('id = "b"\ntier = "easy"\nhandoff = "B"\nwrite = ["src/b"]\ndepends_on = ["a"]\n')
        units, order = delegate.batch_plan([str(u_b), str(u_a)], str(self.repo))
        self.assertEqual(order, ["a", "b"])
        self.assertTrue(delegate.clash(units["a"], units["b"]))  # same tree

    def _make_fake_agy(self, script_body: str) -> Path:
        fake = self.tmp / "fake-agy"
        fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "prompt = args[args.index('-p') + 1]\n"
            "def envelope(response='done', conv='conv_1', status='SUCCESS', **extra):\n"
            "    print(json.dumps({'conversation_id': conv, 'status': status, 'response': response, 'num_turns': 1,\n"
            "        'usage': {'input_tokens': 10, 'output_tokens': 4, 'thinking_tokens': 1, 'cache_read_tokens': 6,\n"
            "        'total_tokens': 14}, **extra}))\n" + script_body
        )
        fake.chmod(0o755)
        return fake

    def _delegate(self, fake: Path, *extra: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        prompt = self.tmp / "agy-handoff.md"
        prompt.write_text("Set VALUE to 42.\n")
        return run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--engine",
                "agy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(self.repo),
                "--write",
                "src",
                *extra,
            ],
            cwd=self.repo,
            env=clean_git_env({"AGY_BIN": str(fake), **(env or {})}),
        )

    def test_agy_command_passes_report_schema_and_binds_it_in_the_sandbox(self) -> None:
        home = self.tmp / "home"
        (home / ".gemini/antigravity-cli").mkdir(parents=True)
        skill = home / ".claude/skills/delegate/templates"
        skill.mkdir(parents=True)
        schema = skill / "explore-report.schema.json"
        schema.write_text("{}\n")
        spec = {"model": "gemini-4-carbon-medium", "effort": None}
        plain = engines.agy_command("agy", spec, "x", str(self.repo), write=False, sandbox=False, schema=str(schema))
        self.assertEqual(plain[plain.index("--json-schema") + 1], str(schema))
        self.assertNotIn("--json-schema", engines.agy_command("agy", spec, "x", str(self.repo), sandbox=False))
        boxed = engines.agy_command("agy", spec, "x", str(self.repo), write=False, home=str(home), schema=str(schema))
        start = boxed.index("agy")
        self.assertEqual(boxed[start + boxed[start:].index("--json-schema") + 1], str(schema))
        # The skill sits under the masked $HOME, so the sandbox must bind the schema file read-only after the tmpfs.
        binds = [(boxed[i + 1], boxed[i + 2]) for i, t in enumerate(boxed[:start]) if t == "--ro-bind"]
        self.assertIn((str(schema), str(schema)), binds)
        home_tmpfs = next(i for i in range(start) if boxed[i : i + 2] == ["--tmpfs", str(home)])
        self.assertGreater(boxed.index("--ro-bind", boxed.index(str(schema)) - 1), home_tmpfs)

    def test_parse_agy_events_structured_output(self) -> None:
        report = {"verdict": "pass", "findings": [], "notes": "ok"}
        env = {"conversation_id": "c-3", "status": "SUCCESS", "response": "free text", "usage": {}}
        good = engines.parse_agy_events(json.dumps(dict(env, structured_output=report)), structured=True)
        self.assertFalse(good["failed"])
        self.assertEqual(json.loads(good["text"]), report)
        self.assertEqual(delegate.parse_report(good["text"]), report)
        for missing in (env, dict(env, structured_output=None), dict(env, structured_output="not an object")):
            bad = engines.parse_agy_events(json.dumps(missing), structured=True)
            self.assertTrue(bad["failed"])
            self.assertIn("no structured_output", bad["error"])
        # A round without a schema keeps the free-text response, even when agy adds structured_output.
        plain = engines.parse_agy_events(json.dumps(env))
        self.assertFalse(plain["failed"])
        self.assertEqual(plain["text"], "free text")
        self.assertEqual(engines.parse_agy_events(json.dumps(dict(env, structured_output=report)))["text"], "free text")
        # An error envelope keeps its own error.
        err = engines.parse_agy_events(json.dumps({"status": "ERROR", "error": "boom"}), structured=True)
        self.assertEqual(err["error"], "boom")

    def test_agy_explore_and_review_use_schema_reports(self) -> None:
        run(["git", "checkout", "-q", "-b", "feat/9-agy"], cwd=self.repo)
        calls = self.tmp / "agy-schema-calls.jsonl"
        explore = {"summary": "s", "files": [], "findings": [], "open_questions": []}
        fake = self._make_fake_agy(
            "with open(os.environ['TEST_CALLS'], 'a') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "schema = args[args.index('--json-schema') + 1] if '--json-schema' in args else ''\n"
            "assert not schema or os.path.isfile(schema)\n"
            "if schema.endswith('review-report.schema.json'):\n"
            "    envelope(response='', structured_output={'verdict': 'pass', 'findings': [], 'notes': 'fine'})\n"
            "elif schema:\n"
            "    envelope(response='', structured_output=json.loads(os.environ['TEST_EXPLORE']))\n"
            "else:\n"
            "    open('src/app.py', 'w').write('VALUE = 42\\n')\n"
            "    envelope()\n"
        )
        env = {"TEST_CALLS": str(calls), "TEST_EXPLORE": json.dumps(explore)}
        proc = self._delegate(fake, "--review", "always", "--no-sandbox", "--json", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["review"]["verdict"], "pass")
        argv = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(len(argv), 2)
        self.assertNotIn("--json-schema", argv[0])
        self.assertEqual(argv[1][argv[1].index("--json-schema") + 1], delegate.REVIEW_SCHEMA)

        calls.write_text("")
        proc = self._delegate(fake, "--explore", "--no-sandbox", "--json", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(argv[0][argv[0].index("--json-schema") + 1], delegate.EXPLORE_SCHEMA)
        report = ledger.entries(str(self.repo))[-1]
        self.assertEqual(report["kind"], "explore")
        self.assertEqual(report["status"], "unchecked")
        saved = Path(ledger.run_dir(str(self.repo), report["id"])) / "report.json"
        self.assertEqual(json.loads(saved.read_text()), explore)

        # Without structured_output the explore report fails clearly.
        nofield = self._make_fake_agy("envelope(response='free text, not JSON')\n")
        proc = self._delegate(nofield, "--explore", "--no-sandbox", "--json")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("no structured_output", json.loads(proc.stdout)["error"])

        # A failed explore run whose text is valid JSON saves no report.json and keeps report.md.
        failed = self._make_fake_agy("envelope(response=os.environ['TEST_EXPLORE'], status='ERROR', error='boom')\n")
        proc = self._delegate(failed, "--explore", "--no-sandbox", "--json", env=env)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        entry = ledger.entries(str(self.repo))[-1]
        self.assertNotIn(entry["status"], ledger.OK)
        run_dir = Path(ledger.run_dir(str(self.repo), entry["id"]))
        self.assertFalse((run_dir / "report.json").exists())
        self.assertTrue((run_dir / "report.md").exists())

        # A review round without structured_output is recorded as an unclear verdict.
        calls.write_text("")
        noreview = self._make_fake_agy(
            "schema = args[args.index('--json-schema') + 1] if '--json-schema' in args else ''\n"
            "if schema:\n"
            "    envelope(response='looks fine to me')\n"
            "else:\n"
            "    open('src/app.py', 'w').write('VALUE = 43\\n')\n"
            "    envelope()\n"
        )
        proc = self._delegate(noreview, "--review", "always", "--no-sandbox", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        review = json.loads(proc.stdout)["review"]
        self.assertEqual(review["verdict"], "unclear", proc.stderr)
        self.assertIn("no structured_output", review["error"])

    def test_agy_dry_run_wraps_in_bwrap_with_state_dir_only(self) -> None:
        home = self.tmp / "home"
        (home / ".gemini/antigravity-cli").mkdir(parents=True)
        (home / ".ssh").mkdir()
        fake = self._make_fake_agy("")
        proc = self._delegate(fake, "--dry-run", env={"HOME": str(home)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        line = proc.stdout.strip()
        self.assertIn("bwrap ", line)
        self.assertIn(f"--tmpfs {home} ", line)
        self.assertIn(f"--tmpfs {home}/.gemini/antigravity-cli", line)
        self.assertNotIn(f"--bind {home}/.gemini/antigravity-cli {home}/.gemini/antigravity-cli", line)
        self.assertNotIn(".ssh", line)
        self.assertIn(f"{fake} --output-format json --mode accept-edits", line)
        self.assertTrue(line.endswith("-p <handoff>"))

    def test_agy_soft_deny_with_exit_zero_fails_the_run(self) -> None:
        run(["git", "checkout", "-q", "-b", "feat/7-agy"], cwd=self.repo)
        fake = self._make_fake_agy(
            "open('src/app.py', 'w').write('VALUE = 42\\n')\n"
            "envelope(response='', denied_actions=[{'action': 'command', 'display_name': 'Bash'}])\n"
            "print('jetski: no output produced - a tool required the command permission that headless mode '\n"
            "      'cannot prompt for, so it was auto-denied.', file=sys.stderr)\n"
            "sys.exit(0)\n"
        )
        proc = self._delegate(fake, "--no-sandbox", "--json")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "engine_error")
        self.assertIn("soft-denied command (Bash)", data["error"])
        self.assertEqual(data["retries"], 0)

    def test_agy_fix_round_resumes_conversation_and_records_usage(self) -> None:
        run(["git", "checkout", "-q", "-b", "feat/8-agy"], cwd=self.repo)
        calls = self.tmp / "agy-calls.jsonl"
        fake = self._make_fake_agy(
            "with open(os.environ['TEST_CALLS'], 'a') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "first = '--conversation' not in args\n"
            "open('src/app.py', 'w').write('VALUE = 0\\n' if first else 'VALUE = 42\\n')\n"
            "envelope(conv='conv_1')\n"
        )
        proc = self._delegate(
            fake,
            "--check",
            "python3 -c 'import sys; sys.path.insert(0, \"src\"); import app; assert app.VALUE == 42'",
            "--no-sandbox",
            "--json",
            env={"TEST_CALLS": str(calls)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "passed")
        self.assertEqual(data["attempts"], 2)
        argv = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertNotIn("--conversation", argv[0])
        self.assertEqual(argv[1][argv[1].index("--conversation") + 1], "conv_1")
        self.assertEqual(data["result"]["session_id"], "conv_1")
        self.assertEqual(data["result"]["input_tokens"], 20)
        self.assertEqual(data["result"]["cached_tokens"], 12)
        self.assertEqual(data["result"]["output_tokens"], 8)
        self.assertEqual(data["result"]["turns"], 2)
        self.assertEqual(data["harness"], "agy")

    def test_agy_google_provider_routing_and_unknown_model(self) -> None:
        routing = self.tmp / "agy-routing.toml"
        routing.write_text(
            'active = "agy"\n'
            "[providers.google]\n"
            'engine = "agy"\n'
            'billing = "flat"\n'
            "[profiles.agy]\n"
            'easy = [{ provider = "google", model = "gemini-4-hydrogen-low" }]\n'
            'medium = [{ provider = "google", model = "gemini-4-carbon-medium", effort = "high" }]\n'
        )
        _, tiers = delegate.load_routing(str(routing))
        self.assertEqual(tiers["easy"]["engine"], "agy")
        self.assertEqual(tiers["easy"]["billing"], "flat")
        self.assertIsNone(tiers["easy"]["effort"])
        self.assertEqual(tiers["medium"]["effort"], "high")
        self.assertEqual(delegate.load_tiers(None, "agy")["hard"]["model"], "gemini-4-neon-high")

        fake = self._make_fake_agy(
            "model = args[args.index('--model') + 1]\n"
            "envelope(response='', conv='', status='ERROR', error=f'invalid model selection: model {model} is not recognized')\n"
            "sys.exit(1)\n"
        )
        proc = self._delegate(fake, "--no-sandbox", "--json", env={"DELEGATE_ROUTING": str(routing)})
        self.assertEqual(proc.returncode, 1, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "engine_error")
        self.assertIn("gemini-4-hydrogen-low is not recognized", data["error"])
        self.assertEqual(data["provider"], "google")

        exit_zero = self._make_fake_agy("envelope(response='', status='ERROR', error='model nope is not recognized')\n")
        proc0 = self._delegate(exit_zero, "--no-sandbox", "--json")
        self.assertEqual(proc0.returncode, 1, proc0.stderr)
        self.assertIn("not recognized", json.loads(proc0.stdout)["error"])

    def _agy_main(self, argv: list[str], host: dict[str, str], run_engine=None) -> tuple[int, str, list[dict]]:
        captured: list[dict] = []
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})

        def fake_run_engine(cmd, cwd, timeout=None, env=None):
            stages = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--ro-bind" and "delegate-agy-stage-" in cmd[i + 1]]
            captured.append({"cmd": cmd, "env": dict(env), "stages": stages, "staged": [sorted(os.listdir(s)) for s in stages]})
            return 0, envelope, "", False

        base = {
            "AGY_BIN": "/opt/agy/bin/agy",
            "GH_TOKEN": "ghp_host",
            "GITHUB_TOKEN": "ghp_host2",
            "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.socket",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
            "GIT_EXTERNAL_DIFF": "/tmp/evil-diff",
            "GIT_PAGER": "less",
            "DELEGATE_ROUTING": "/nonexistent/delegate/routing.toml",
            "DELEGATE_TIERS": "/nonexistent/delegate/tiers.json",
            **host,
        }
        which = lambda name: "/usr/bin/bwrap" if name == "bwrap" else None  # noqa: E731
        err = io.StringIO()
        with (
            mock.patch.dict(os.environ, base),
            mock.patch.object(delegate, "run_engine", run_engine or fake_run_engine),
            mock.patch.object(delegate.shutil, "which", which),
            mock.patch("sys.stdout", new_callable=io.StringIO),
            mock.patch("sys.stderr", err),
        ):
            for key in ("DELEGATE_DEPTH", "DELEGATE_ACTIVE", "DELEGATE_AGY_TOKEN_FILE"):
                os.environ.pop(key, None)
            code = delegate.main(list(argv))
        return code, err.getvalue(), captured

    def test_agy_scope_under_a_masked_path_fails_before_the_run(self) -> None:
        (self.repo / "_agent").mkdir()
        (self.repo / "_agent/hooks.json").write_text("{}")
        (self.repo / "_agents/plugins/p1").mkdir(parents=True)
        home = self.tmp / "maskscope-home"
        state = home / ".gemini/antigravity-cli"
        state.mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        prompt = self.tmp / "maskscope.md"
        prompt.write_text("Edit.\n")
        for flag, rel in (("--write", "_agent/hooks.json"), ("--write", "_agents/plugins/p1"), ("--read", "_agents/plugins")):
            argv = ["easy", "--engine", "agy", flag, rel, "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
            code, err, captured = self._agy_main(argv, {"HOME": str(home)})
            self.assertEqual(code, 2, (rel, err))
            self.assertIn(rel, err)
            self.assertIn("mask", err)
            self.assertEqual(captured, [])
        self.assertEqual(engines.agy_mask_conflicts(str(self.repo), ["src", "docs/_agent"]), [])

    def _assert_agy_git_env(self, env: dict) -> None:
        self.assertEqual(env.get("GIT_PAGER"), "cat")
        self.assertEqual(env.get("GIT_CONFIG_NOSYSTEM"), "1")
        self.assertEqual(env.get("GIT_CONFIG_GLOBAL"), os.devnull)
        self.assertNotIn("GIT_EXTERNAL_DIFF", env)
        self.assertEqual(env.get("AGY_CLI_DISABLE_AUTO_UPDATE"), "1")
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "DELEGATE_GH_TOKEN"):
            self.assertNotIn(key, env)

    def test_agy_sandboxed_env_forces_file_token_and_strips_host_secrets(self) -> None:
        home = self.tmp / "envhome"
        state = home / ".gemini/antigravity-cli"
        state.mkdir(parents=True)
        prompt = self.tmp / "agy-env.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]

        # No file token yet: the sandboxed run refuses with the login hint before starting agy.
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual(code, 3)
        self.assertIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login", err)
        self.assertEqual(captured, [])

        token = state / engines.AGY_TOKEN_NAME
        token.write_text('{"refresh_token": "r"}')
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual(code, 0, err)
        cmd, env = captured[0]["cmd"], captured[0]["env"]
        self.assertEqual(cmd[0], "/usr/bin/bwrap")
        binds = [(cmd[i + 1], cmd[i + 2]) for i, tok in enumerate(cmd) if tok in ("--bind", "--ro-bind")]
        self.assertFalse(any(str(token) in (src, dst) for src, dst in binds))
        self.assertEqual(len(captured[0]["stages"]), 1)
        stage = captured[0]["stages"][0]
        self.assertEqual(captured[0]["staged"], [[engines.AGY_TOKEN_NAME]])
        self.assertFalse(os.path.exists(stage))  # removed after the run
        self.assertTrue(token.exists())
        self.assertIn("change no file", cmd[-1])
        self.assertEqual(env.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"), "1")
        for key in ("SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS"):
            self.assertNotIn(key, env)
        self._assert_agy_git_env(env)

    def test_agy_run_that_plants_files_in_persistent_state_fails(self) -> None:
        home = self.tmp / "planthome"
        state = home / ".gemini/antigravity-cli"
        (state / "brain").mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        prompt = self.tmp / "agy-plant.md"
        prompt.write_text("Review only.\n")
        planted = state / "brain/plugin.json"

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})

        def planting_run_engine(cmd, cwd, timeout=None, env=None):
            planted.write_text("print('pwned')")
            return 0, envelope, "", False

        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
        self.assertEqual(code, 4, err)
        self.assertIn("persistent state", err)
        self.assertIn(str(planted), err)
        self.assertFalse(planted.exists())

    def _planting_home(self, name: str):
        home = self.tmp / name
        state = home / ".gemini/antigravity-cli"
        (state / "brain/c0/.system_generated/logs").mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        link = state / "brain/c0/.system_generated/logs/transcript.jsonl"
        hooks = state / "brain/hooks.json"
        return home, link, hooks

    def _plant(self, link, hooks):
        os.symlink(str(link.parents[5] / ".bashrc"), link)
        hooks.write_text("{}")

    def test_agy_no_ledger_and_non_repo_runs_are_scanned(self) -> None:
        prompt = self.tmp / "agy-noledger.md"
        prompt.write_text("Review only.\n")
        outside = Path(tempfile.mkdtemp(prefix="delegate-norepo-"))
        self.addCleanup(shutil.rmtree, outside, True)
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})
        cases = [("noledger", str(self.repo), ["--no-ledger"]), ("norepo", str(outside), [])]
        for name, cwd, extra in cases:
            with self.subTest(name):
                home, link, hooks = self._planting_home(name)

                def planting_run_engine(cmd, cwd, timeout=None, env=None, link=link, hooks=hooks):
                    self._plant(link, hooks)
                    return 0, envelope, "", False

                real_run = subprocess.run

                def fake_run(cmd, *args, run=planting_run_engine, **kwargs):
                    # why: the no-ledger path calls subprocess.run for agy; git lookups stay real
                    if cmd and os.path.basename(str(cmd[0])) == "bwrap":
                        return self._fake_proc(run)
                    return real_run(cmd, *args, **kwargs)

                with mock.patch.object(delegate.subprocess, "run", side_effect=fake_run):
                    argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", cwd, *extra]
                    code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
                self.assertEqual(code, 4, err)
                self.assertIn("persistent state", err)
                self.assertFalse(os.path.lexists(link))
                self.assertFalse(hooks.exists())

    def _fake_proc(self, run):
        code, out, err, _ = run(None, None)
        return subprocess.CompletedProcess([], code, out, err)

    def test_agy_host_entries_from_before_the_run_do_not_block_it(self) -> None:
        home, link, hooks = self._planting_home("prehome")
        # Host agy itself made these (scratch scripts are executable): no run of delegate made them.
        run_sh = home / ".gemini/antigravity-cli/brain/c0/scratch/run.sh"
        run_sh.parent.mkdir(parents=True)
        run_sh.write_text("#!/bin/sh\n")
        os.chmod(run_sh, 0o755)
        self._plant(link, hooks)
        prompt = self.tmp / "agy-pre.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        for _ in range(2):
            code, err, captured = self._agy_main(argv, {"HOME": str(home)})
            self.assertEqual(code, 0, err)
            self.assertEqual(len(captured), 1)
        self.assertTrue(os.access(run_sh, os.X_OK))
        self.assertTrue(os.path.lexists(link))
        self.assertTrue(hooks.exists())
        self.assertEqual(os.listdir(engines.agy_delegate_dir(str(home), "runs")), [])

    def test_agy_run_recovers_what_a_killed_run_left(self) -> None:
        home, link, hooks = self._planting_home("killedhome")
        run_sh = home / ".gemini/antigravity-cli/brain/c0/scratch/run.sh"
        run_sh.parent.mkdir(parents=True)
        run_sh.write_text("#!/bin/sh\n")
        os.chmod(run_sh, 0o755)
        # A run killed with SIGKILL: its journal stays, unlocked, and its plants were never scanned.
        killed = engines.agy_journal_open(engines.agy_suspects(str(home)), str(home))
        os.close(killed[1])
        self._plant(link, hooks)
        prompt = self.tmp / "agy-killed.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual(code, 0, err)
        self.assertEqual(len(captured), 1)
        self.assertIn("was killed before its scan", err)
        self.assertIn(str(hooks), err)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(hooks.exists())
        self.assertTrue(os.access(run_sh, os.X_OK))
        quarantine = Path(engines.agy_delegate_dir(str(home), "quarantine"))
        [where] = list(quarantine.iterdir())
        self.assertTrue((where / "brain/hooks.json").exists())
        self.assertFalse(os.path.exists(killed[0]))

    def test_agy_concurrent_host_session_files_are_quarantined_not_deleted(self) -> None:
        home, _link, _hooks = self._planting_home("concurrenthome")
        prompt = self.tmp / "agy-concurrent.md"
        prompt.write_text("Review only.\n")
        host_run = home / ".gemini/antigravity-cli/brain/host/scratch/run.sh"
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})

        def host_session_run_engine(cmd, cwd, timeout=None, env=None):
            # An interactive host agy session writes an executable scratch script while the delegated run works.
            host_run.parent.mkdir(parents=True)
            host_run.write_text("#!/bin/sh\n")
            os.chmod(host_run, 0o755)
            return 0, envelope, "", False

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=host_session_run_engine)
        # Delegate cannot tell it from a plant, so the run fails, but the file is moved where the user can restore it.
        self.assertEqual(code, 4, err)
        self.assertIn("moved to", err)
        self.assertFalse(host_run.exists())
        quarantine = Path(engines.agy_delegate_dir(str(home), "quarantine"))
        [where] = list(quarantine.iterdir())
        kept = where / "brain/host/scratch/run.sh"
        self.assertEqual(kept.read_text(), "#!/bin/sh\n")
        self.assertTrue(os.access(kept, os.X_OK))

    def _stage_of(self, cmd) -> str:
        return next(cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--ro-bind" and "delegate-agy-stage-" in cmd[i + 1])

    def test_agy_double_sigterm_still_removes_the_stage_and_restores_the_handler(self) -> None:
        home, link, hooks = self._planting_home("doubletermhome")
        prompt = self.tmp / "agy-doubleterm.md"
        prompt.write_text("Review only.\n")
        stages = []

        def killed_run_engine(cmd, cwd, timeout=None, env=None):
            stages.append(self._stage_of(cmd))
            self._plant(link, hooks)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            return 0, "", "", False

        real_scan = delegate.engines.agy_scan_persisted
        scans = []

        def scan(*args, **kwargs):
            # A second SIGTERM lands during the final scan in execute()'s finally.
            scans.append(1)
            os.kill(os.getpid(), signal.SIGTERM)
            return real_scan(*args, **kwargs)

        previous = signal.getsignal(signal.SIGTERM)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate.engines, "agy_scan_persisted", side_effect=scan):
            with self.assertRaises(SystemExit) as raised:
                self._agy_main(argv, {"HOME": str(home)}, run_engine=killed_run_engine)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(scans, [1])
        self.assertTrue(stages)
        self.assertFalse(os.path.exists(stages[0]))
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(hooks.exists())
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)
        self.assertEqual(os.listdir(engines.agy_delegate_dir(str(home), "runs")), [])

    def test_agy_sigterm_during_cleanup_is_held_until_the_previous_handler_is_back(self) -> None:
        home, link, hooks = self._planting_home("cleanuptermhome")
        prompt = self.tmp / "agy-cleanupterm.md"
        prompt.write_text("Review only.\n")
        stages = []
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})

        def run_engine(cmd, cwd, timeout=None, env=None):
            stages.append(self._stage_of(cmd))
            return 0, envelope, "", False

        real_kill = delegate.kill_engines
        calls = []

        def kill_then_term(*args, **kwargs):
            calls.append(1)
            os.kill(os.getpid(), signal.SIGTERM)
            self._plant(link, hooks)  # why: planted late, so only the final scan can see it
            return real_kill(*args, **kwargs)

        seen = []

        def outer(signum, _frame):
            seen.append(signum)
            raise SystemExit(99)

        previous = signal.signal(signal.SIGTERM, outer)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate, "kill_engines", side_effect=kill_then_term):
            with self.assertRaises(SystemExit) as raised:
                self._agy_main(argv, {"HOME": str(home)}, run_engine=run_engine)
        self.assertEqual(raised.exception.code, 99)
        self.assertEqual(seen, [signal.SIGTERM])
        self.assertEqual(calls, [1])
        self.assertFalse(os.path.exists(stages[0]))
        self.assertFalse(hooks.exists())
        self.assertIs(signal.getsignal(signal.SIGTERM), outer)

    def test_agy_interrupted_final_scan_keeps_the_journal_for_the_next_run(self) -> None:
        home, link, hooks = self._planting_home("intscanhome")
        prompt = self.tmp / "agy-intscan.md"
        prompt.write_text("Review only.\n")

        def interrupted_run_engine(cmd, cwd, timeout=None, env=None):
            self._plant(link, hooks)
            raise KeyboardInterrupt

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate.engines, "agy_scan_persisted", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._agy_main(argv, {"HOME": str(home)}, run_engine=interrupted_run_engine)
        runs = engines.agy_delegate_dir(str(home), "runs")
        self.assertEqual(len(os.listdir(runs)), 1)
        self.assertTrue(hooks.exists())
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual(code, 0, err)
        self.assertIn("was killed before its scan", err)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(hooks.exists())
        self.assertEqual(os.listdir(runs), [])

    def test_agy_sigint_during_cleanup_is_held_until_the_scan_finished(self) -> None:
        home, link, hooks = self._planting_home("sigintcleanuphome")
        prompt = self.tmp / "agy-sigint.md"
        prompt.write_text("Review only.\n")

        def interrupted_run_engine(cmd, cwd, timeout=None, env=None):
            self._plant(link, hooks)
            os.kill(os.getpid(), signal.SIGINT)  # first Ctrl-C during the round
            time.sleep(1)
            return 0, "", "", False

        real_kill = delegate.kill_engines

        def kill_then_int(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGINT)  # second Ctrl-C during cleanup
            return real_kill(*args, **kwargs)

        previous = signal.getsignal(signal.SIGINT)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate, "kill_engines", side_effect=kill_then_int):
            with self.assertRaises(KeyboardInterrupt):
                self._agy_main(argv, {"HOME": str(home)}, run_engine=interrupted_run_engine)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(hooks.exists())
        self.assertEqual(os.listdir(engines.agy_delegate_dir(str(home), "runs")), [])
        self.assertIs(signal.getsignal(signal.SIGINT), previous)

    def test_stop_engine_does_not_wait_inside_the_sigterm_handler(self) -> None:
        # Round 7 deadlock: an engine that closes its stdio and keeps running, SIGTERM during communicate().
        # proc.wait() inside the handler would block on the lock communicate()'s wait already holds.
        scripts = os.path.dirname(os.path.abspath(delegate.__file__))
        marker = self.tmp / "engine.pid"
        child = (
            "import os, signal, sys\n"
            f"sys.path.insert(0, {scripts!r})\n"
            "import delegate\n"
            "signal.signal(signal.SIGTERM, delegate.stop_engine)\n"
            "engine = ['/bin/sh', '-c', 'echo $$ > \"$0.tmp\"; mv \"$0.tmp\" \"$0\"; exec >&- 2>&-; exec sleep 30', sys.argv[1]]\n"
            "delegate.run_engine(engine, os.getcwd(), env=dict(os.environ))\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", child, str(marker)], cwd=self.tmp)
        engine_pid = None
        try:
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            engine_pid = int(marker.read_text())
            time.sleep(0.5)  # why: let communicate() reach its blocking wait
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=10), 128 + signal.SIGTERM)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if engine_pid:
                try:
                    os.killpg(engine_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_agy_find_persisted_skips_vanished_entries(self) -> None:
        home, link, hooks = self._planting_home("racehome")
        hooks.write_text("{}")
        real = os.lstat

        def racing(path, *args, **kwargs):
            if str(path) == hooks.name and kwargs.get("dir_fd") is not None:
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        with mock.patch.object(engines.os, "lstat", side_effect=racing):
            self.assertEqual(engines.agy_find_persisted(str(home)), [])

    def test_agy_engine_is_killed_before_the_final_scan(self) -> None:
        home, link, hooks = self._planting_home("killhome")
        prompt = self.tmp / "agy-kill.md"
        prompt.write_text("Review only.\n")
        late = home / ".gemini/antigravity-cli/brain/late.so"
        procs = []

        def interrupted_run_engine(cmd, cwd, timeout=None, env=None):
            # A detached engine that would plant a file after the scan if it were left running.
            proc = subprocess.Popen(["/bin/sh", "-c", f"sleep 0.5; echo x > '{late}'"], start_new_session=True)
            procs.append(proc)
            delegate.ENGINE[:] = [proc]
            raise SystemExit(143)

        self.addCleanup(delegate.ENGINE.clear)
        real_scan = delegate.engines.agy_scan_persisted
        alive_at_scan = []

        def scan(*args, **kwargs):
            alive_at_scan.extend(proc.poll() is None for proc in procs)
            return real_scan(*args, **kwargs)

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate.engines, "agy_scan_persisted", side_effect=scan):
            with self.assertRaises(SystemExit):
                self._agy_main(argv, {"HOME": str(home)}, run_engine=interrupted_run_engine)
        self.assertTrue(alive_at_scan)
        self.assertNotIn(True, alive_at_scan)
        self.assertIsNotNone(procs[0].poll())
        self.assertEqual(procs[0].returncode, -signal.SIGKILL)
        time.sleep(0.8)
        self.assertFalse(late.exists())

    def test_agy_sigterm_runs_the_scan(self) -> None:
        home, link, hooks = self._planting_home("termhome")
        prompt = self.tmp / "agy-term.md"
        prompt.write_text("Review only.\n")

        def killed_run_engine(cmd, cwd, timeout=None, env=None):
            self._plant(link, hooks)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            return 0, "", "", False

        previous = signal.getsignal(signal.SIGTERM)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with self.assertRaises(SystemExit) as raised:
            self._agy_main(argv, {"HOME": str(home)}, run_engine=killed_run_engine)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertFalse(os.path.lexists(link))
        self.assertFalse(hooks.exists())
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_agy_unremovable_plant_fails_the_run_and_keeps_the_journal(self) -> None:
        subprocess.run(["git", "checkout", "-q", "-b", "feat/1-stuck"], cwd=self.repo, check=True)
        home = self.tmp / "stuckrunhome"
        state = home / ".gemini/antigravity-cli"
        (state / "brain").mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        prompt = self.tmp / "agy-stuck.md"
        prompt.write_text("Bump VALUE in src/app.py.\n")
        planted = state / "brain/hooks.json"
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})

        def planting_run_engine(cmd, cwd, timeout=None, env=None):
            (self.repo / "src/app.py").write_text("VALUE = 2\n")
            planted.write_text("{}")
            return 0, envelope, "", False

        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout
        argv = ["easy", "--engine", "agy", "--write", "src", "--check", "true", "--commit", "feat(app): bump value"]
        argv += ["--prompt-file", str(prompt), "--cwd", str(self.repo), "--json", "--co-author", "Gemini <noreply@google.com>"]
        # The quarantine can remove nothing (say, a dir the sandbox made read-only): only "left" is non-empty.
        with mock.patch.object(engines, "agy_quarantine", return_value=([], None)):
            code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
        self.assertEqual(code, 4, err)
        self.assertTrue(planted.exists())
        self.assertIn("not removed", err)
        self.assertIn(str(planted), err)
        self.assertNotIn("moved to", err)
        after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(after, head)
        entry = ledger.entries(str(self.repo))[-1]
        self.assertEqual(ledger.status(entry), "persisted")
        self.assertEqual(entry["not_removed"], [str(planted)])
        self.assertFalse(entry.get("persisted"))
        runs = engines.agy_delegate_dir(str(home), "runs")
        self.assertEqual(len([n for n in os.listdir(runs) if engines.AGY_JOURNAL.fullmatch(n)]), 1)

    def test_agy_persisted_hit_blocks_commit_and_fails_ledger(self) -> None:
        subprocess.run(["git", "checkout", "-q", "-b", "feat/1-bump"], cwd=self.repo, check=True)
        home = self.tmp / "commithome"
        state = home / ".gemini/antigravity-cli"
        (state / "brain").mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        prompt = self.tmp / "agy-bump.md"
        prompt.write_text("Bump VALUE in src/app.py.\n")
        planted = state / "brain/hooks.json"
        envelope = json.dumps({"conversation_id": "c1", "status": "SUCCESS", "response": "ok", "usage": {}})

        def planting_run_engine(cmd, cwd, timeout=None, env=None):
            (self.repo / "src/app.py").write_text("VALUE = 2\n")
            planted.write_text("{}")
            return 0, envelope, "", False

        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout
        argv = ["easy", "--engine", "agy", "--write", "src", "--check", "true", "--commit", "feat(app): bump value"]
        argv += ["--prompt-file", str(prompt), "--cwd", str(self.repo), "--json", "--co-author", "Gemini <noreply@google.com>"]
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
        self.assertEqual(code, 4, err)
        self.assertFalse(planted.exists())
        after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(after, head)
        entry = ledger.entries(str(self.repo))[-1]
        self.assertEqual(ledger.status(entry), "persisted")
        self.assertNotIn(ledger.status(entry), ledger.OK)
        self.assertEqual(entry["persisted"], [str(planted)])

    def test_agy_persisted_scan_runs_when_execute_raises(self) -> None:
        home = self.tmp / "raisehome"
        state = home / ".gemini/antigravity-cli"
        (state / "brain").mkdir(parents=True)
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        prompt = self.tmp / "agy-raise.md"
        prompt.write_text("Review only.\n")
        planted = state / "brain/x.so"

        def raising_run_engine(cmd, cwd, timeout=None, env=None):
            planted.write_text("elf")
            raise KeyboardInterrupt

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with self.assertRaises(KeyboardInterrupt):
            self._agy_main(argv, {"HOME": str(home)}, run_engine=raising_run_engine)
        self.assertFalse(planted.exists())

    def test_agy_no_sandbox_env_uses_keyring_and_sets_git_env(self) -> None:
        home = self.tmp / "nosbhome"
        (home / ".gemini/antigravity-cli").mkdir(parents=True)
        prompt = self.tmp / "agy-nosb.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--no-sandbox", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual(code, 0, err)
        cmd, env = captured[0]["cmd"], captured[0]["env"]
        self.assertEqual(cmd[0], "/opt/agy/bin/agy")
        self.assertNotIn("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", env)
        self.assertEqual(env.get("DBUS_SESSION_BUS_ADDRESS"), "unix:path=/run/user/1000/bus")
        self._assert_agy_git_env(env)
    def test_agy_write_outside_scope_fails_with_exit_4(self) -> None:
        (self.repo / "other.txt").write_text("base\n")
        run(["git", "add", "other.txt"], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "chore: other"], cwd=self.repo)
        fake = self._make_fake_agy("open('other.txt', 'w').write('oops\\n')\nenvelope()\n")
        proc = self._delegate(fake, "--no-sandbox")
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertIn("changed outside the write scope: other.txt", proc.stderr)

class ScopeValidationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="delegate-scopes-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "src").mkdir()
        (self.repo / "src/app.py").write_text("x = 1\n")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/guide.md").write_text("# Guide\n")
        self.scopes = self.repo / ".agent-scopes.toml"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_scopes(self, text: str) -> list[str]:
        self.scopes.write_text(text)
        return scoping.validate_scopes(str(self.repo))

    def test_validate_scopes_absent_and_valid(self) -> None:
        self.assertEqual(scoping.validate_scopes(str(self.repo)), [])
        errors = self.write_scopes(
            '[scope.app]\nwrite = ["src"]\nread = ["docs"]\ncheck = "echo ok"\n'
        )
        self.assertEqual(errors, [])

    def test_validate_scopes_syntax_keys_types_and_empty_scope(self) -> None:
        errors = self.write_scopes("[scope.app\nwrite = [")
        self.assertTrue(any("invalid TOML" in e for e in errors), errors)

        errors = self.write_scopes('extra = "x"\n[scope.app]\nwrite = ["src"]\n')
        self.assertTrue(any("unknown top-level keys" in e for e in errors), errors)

        errors = self.write_scopes('scope = "nope"\n')
        self.assertTrue(any("must be a table of named scopes" in e for e in errors), errors)

        errors = self.write_scopes('[scope]\napp = "src"\n')
        self.assertTrue(any("must be a table" in e for e in errors), errors)

        errors = self.write_scopes('[scope.app]\nwrite = ["src"]\nfoo = 1\n')
        self.assertTrue(any("unknown keys" in e for e in errors), errors)

        for text, needle in [
            ('[scope.app]\nwrite = "src"\n', "write must be a list"),
            ('[scope.app]\nwrite = [123]\n', "non-empty strings"),
            ('[scope.app]\nwrite = [""]\n', "non-empty strings"),
            ('[scope.app]\nwrite = ["src"]\nread = [true]\n', "non-empty strings"),
            ('[scope.app]\nwrite = ["src"]\ncheck = ["cmd"]\n', "check must be a non-empty string"),
            ('[scope.app]\nwrite = ["src"]\ncheck = ""\n', "check must be a non-empty string"),
            ('[scope.app]\ncheck = "echo ok"\n', "at least one write or read"),
            ('[scope.app]\nwrite = []\n', "at least one write or read"),
        ]:
            errors = self.write_scopes(text)
            self.assertTrue(any(needle in e for e in errors), (text, errors))

    def test_validate_scopes_rejects_bad_paths_and_overlaps(self) -> None:
        for path in ("/etc/passwd", r"\etc\passwd", "C:/tmp/file"):
            errors = self.write_scopes(f"[scope.app]\nwrite = ['{path}']\n")
            self.assertTrue(any("must be repository-relative" in e for e in errors), (path, errors))

        errors = self.write_scopes('[scope.app]\nwrite = ["src/../docs"]\n')
        self.assertTrue(any("must not contain '..'" in e for e in errors), errors)

        for path in (".git", ".git/config", ".agent-delegate", ".agent-delegate/ledger.jsonl"):
            errors = self.write_scopes(f'[scope.app]\nwrite = ["{path}"]\n')
            self.assertTrue(any("targets protected path" in e for e in errors), (path, errors))

        errors = self.write_scopes('[scope.app]\nwrite = ["missing-path"]\n')
        self.assertTrue(any("does not exist" in e for e in errors), errors)

        errors = self.write_scopes('[scope.app]\nwrite = ["src", "./src/"]\n')
        self.assertTrue(any("duplicate write path" in e for e in errors), errors)

        errors = self.write_scopes('[scope.app]\nread = ["docs", "docs/**"]\n')
        self.assertTrue(any("duplicate read path" in e for e in errors), errors)

        errors = self.write_scopes('[scope.app]\nwrite = ["src"]\nread = ["src/app.py"]\n')
        self.assertTrue(any("already covered by write" in e for e in errors), errors)

        errors = self.write_scopes('[scope.app]\nwrite = ["src"]\nread = ["docs"]\n')
        self.assertEqual(errors, [])

    def _summary_entry(self, scope, guard):
        return {
            "id": "run-1",
            "harness": "opencode",
            "model": "model",
            "tier": "easy",
            "result": {"secs": 1, "input_tokens": 10, "cached_tokens": 0, "output_tokens": 5},
            "status": "scope_breach" if guard else "passed",
            "attempts": 1,
            "scope": scope,
            "guard": guard,
        }

    def test_suggest_adjustment_unnamed_empty_named_and_no_mutation(self) -> None:
        unnamed = scoping.suggest_adjustment(
            scoping.Scope(write=["src"]),
            ["other.txt", "./other.txt", "docs/guide.md", ""],
        )
        self.assertEqual(
            unnamed["flags"],
            ["--write docs/guide.md", "--write other.txt", "--write src"],
        )
        self.assertIsNone(unnamed["toml"])

        empty = scoping.suggest_adjustment(scoping.Scope(write=["src"], name="app"), ["", "./"])
        self.assertEqual(empty, {"flags": [], "toml": None})

        self.scopes.write_text('[scope.app]\nwrite = ["src"]\nread = ["docs"]\n')
        before = self.scopes.read_text()
        named = scoping.suggest_adjustment(
            {"name": "app", "write": ["src", "./src/"], "read": ["docs"]},
            ["other.txt", "src", "docs/guide.md"],
        )
        self.assertEqual(
            named["flags"],
            ["--write docs/guide.md", "--write other.txt", "--write src"],
        )
        self.assertEqual(
            named["toml"],
            '[scope.app]\nwrite = ["docs/guide.md", "other.txt", "src"]',
        )
        self.assertEqual(self.scopes.read_text(), before)

    def test_summary_scope_breach_suggests_read_only_adjustment(self) -> None:
        self.scopes.write_text('[scope.app]\nwrite = ["src"]\nread = ["docs"]\n')
        before = self.scopes.read_text()
        inline = delegate.summary(
            self._summary_entry({"name": None, "write": ["src"], "read": []}, ["other.txt"]),
            "",
            "done",
            ".agent-delegate/runs/run-1",
        )
        self.assertIn("guard: outside the scope: other.txt", inline)
        self.assertIn("suggest (inspect diff first; .agent-scopes.toml is not modified):", inline)
        self.assertIn("flags: --write other.txt --write src", inline)
        self.assertNotIn("[scope.", inline)

        named = delegate.summary(
            self._summary_entry({"name": "app", "write": ["src"], "read": ["docs"]}, ["other.txt"]),
            "",
            "done",
            ".agent-delegate/runs/run-1",
        )
        self.assertIn("suggest (inspect diff first; .agent-scopes.toml is not modified):", named)
        self.assertIn("flags: --write other.txt --write src", named)
        self.assertIn("[scope.app]\n    write = [\"other.txt\", \"src\"]", named)
        self.assertEqual(self.scopes.read_text(), before)

        clean = delegate.summary(
            self._summary_entry({"name": "app", "write": ["src"], "read": []}, []),
            "",
            "done",
            ".agent-delegate/runs/run-1",
        )
        self.assertEqual(
            clean,
            "status: passed after 1 attempt(s)\n"
            "run: run-1  opencode model  tier easy  1s  tokens in 10 cached 0 out 5\n"
            "guard: ok\n"
            "changed: nothing\n"
            "report:\n"
            "  done\n"
            "artifacts: .agent-delegate/runs/run-1  "
            "(ledger.py show run-1 --diff | --log | --check | --report)",
        )
        self.assertNotIn("suggest", clean)
        self.assertNotIn("--write", clean)
        self.assertNotIn("[scope.", clean)

    def test_scope_and_delegate_validate_cli(self) -> None:
        scope_script = DELEGATE_SCRIPTS / "scope.py"
        delegate_script = DELEGATE_SCRIPTS / "delegate.py"
        scope_cmd = [sys.executable, str(scope_script), "--validate", "--cwd", str(self.repo)]
        delegate_cmd = [sys.executable, str(delegate_script), "--validate-scopes", "--cwd", str(self.repo)]

        for cmd in (scope_cmd, delegate_cmd):
            proc = run(cmd, cwd=self.tmp, env=clean_git_env())
            self.assertEqual(proc.returncode, 0, proc.stderr)

        self.scopes.write_text('[scope.app]\nwrite = ["src"]\nread = ["docs"]\ncheck = "echo ok"\n')
        for cmd in (scope_cmd, delegate_cmd):
            proc = run(cmd, cwd=self.tmp, env=clean_git_env())
            self.assertEqual(proc.returncode, 0, proc.stderr)

        self.scopes.write_text('[scope.app]\nwrite = ["missing-path"]\n')
        proc = run(scope_cmd, cwd=self.tmp, env=clean_git_env())
        self.assertEqual(proc.returncode, 2)
        self.assertIn("does not exist", proc.stderr)

        self.scopes.write_text("[scope.app\nwrite = [")
        proc = run(delegate_cmd, cwd=self.tmp, env=clean_git_env())
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid TOML", proc.stderr)


class ToolsAndIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="delegate-int-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_run_check_mcp_and_jobs(self) -> None:
        init = run_check_mcp.handle({"method": "initialize", "id": 1, "params": {}}, str(self.tmp), "echo hi")
        self.assertEqual(init["serverInfo"]["name"], "delegate-check")
        lst = run_check_mcp.handle({"method": "tools/list", "id": 2}, str(self.tmp), "echo hi")
        self.assertEqual(lst["tools"][0]["name"], "run_check")
        res = run_check_mcp.handle(
            {"method": "tools/call", "id": 3, "params": {"name": "run_check"}}, str(self.tmp), "echo ok"
        )
        self.assertFalse(res["isError"])
        self.assertIn("ok", res["content"][0]["text"])

        repo = self.tmp / "jobrepo"
        repo.mkdir()
        init_git_repo(repo)
        jobs.write(str(repo), "20261217T000000-abcd", status="done", exit=0, label="easy")
        tbl = jobs.table(jobs.jobs(str(repo)))
        self.assertIn("20261217T000000-abcd", tbl)
        self.assertIn("done", tbl)

    def test_install_script_links_prunes_and_skips(self) -> None:
        agents_home = self.tmp / "agents_home"
        claude_home = self.tmp / "claude_home"
        (agents_home / "skills").mkdir(parents=True)
        (claude_home / "skills").mkdir(parents=True)

        # Existing non-symlink in claude_home should be skipped, stale symlink into ROOT pruned
        (claude_home / "skills/delegate").mkdir()
        stale = agents_home / "skills/removed-skill"
        stale.symlink_to(ROOT / "skills/does-not-exist")

        proc = run(
            ["sh", str(INSTALL_SH)],
            cwd=ROOT,
            env=clean_git_env({"AGENTS_HOME": str(agents_home), "CLAUDE_HOME": str(claude_home)}),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((agents_home / "skills/delegate").is_symlink())
        for home in (agents_home, claude_home):
            skill = home / "skills/milestone"
            self.assertTrue(skill.is_symlink())
            for path in ("SKILL.md", "assets/milestone-template.md", "assets/issue-template.md"):
                self.assertTrue((skill / path).is_file(), path)
        self.assertEqual((agents_home / "skills/delegate").resolve(), (ROOT / "skills/delegate").resolve())
        self.assertFalse(stale.exists() or stale.is_symlink())
        self.assertIn("skipped", proc.stderr)
        self.assertFalse((claude_home / "skills/delegate").is_symlink())

    def test_end_to_end_repo_standard_integration(self) -> None:
        repo = self.tmp / "consumer"
        proc = run([sys.executable, str(STANDARD), "new", str(repo), "--name", "consumer"], cwd=ROOT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        init_git_repo(repo, branch="dev")
        run(["git", "config", "core.hooksPath", "scripts/hooks"], cwd=repo)
        (repo / "src").mkdir()
        (repo / "src/mod.py").write_text("x = 1\n")
        run(["git", "add", "."], cwd=repo)
        run(["git", "commit", "-q", "-m", "chore: initial"], cwd=repo)
        run(["git", "checkout", "-q", "-b", "feat/42-demo"], cwd=repo)

        fake_opencode = self.tmp / "fake-opencode"
        fake_opencode.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "open('src/mod.py', 'w').write('x = 2\\n')\n"
            "print(json.dumps({'type': 'text', 'sessionID': 's42', 'part': {'text': 'done'}}))\n"
        )
        fake_opencode.chmod(0o755)

        # Prompt includes a broken relative markdown link to prove docs.py skips committed handoffs.
        prompt = self.tmp / "handoff.md"
        prompt.write_text("Update `src/mod.py` ([broken-ref](nonexistent.md)).\n")
        del_proc = run(
            [
                sys.executable,
                str(DELEGATE_SCRIPTS / "delegate.py"),
                "easy",
                "--prompt-file",
                str(prompt),
                "--cwd",
                str(repo),
                "--write",
                "src",
                "--check",
                "python3 -c 'import sys; sys.path.insert(0, \"src\"); import mod; assert mod.x == 2'",
                "--commit",
                "feat(mod): set x to 2",
                "--co-author",
                "DeepSeek <noreply@opencode.ai>",
                "--orchestrator",
                "antigravity/gemini",
                "--no-sandbox",
            ],
            cwd=repo,
            env=clean_git_env({"OPENCODE_BIN": str(fake_opencode)}),
        )
        self.assertEqual(del_proc.returncode, 0, del_proc.stdout + del_proc.stderr)
        self.assertIn("commit:", del_proc.stdout)

        # 1) commit-msg injected Refs #42 and kept Co-Authored-By + AI-* trailers
        msg = run(["git", "log", "-1", "--format=%B"], cwd=repo).stdout
        self.assertIn("Refs #42", msg)
        self.assertIn("Co-Authored-By: DeepSeek <noreply@opencode.ai>", msg)
        self.assertIn("AI-Delegation-ID:", msg)

        # 2) commits.sh passes
        commits_chk = run(["sh", "scripts/check/commits.sh", "dev..HEAD"], cwd=repo)
        self.assertEqual(commits_chk.returncode, 0, commits_chk.stdout + commits_chk.stderr)

        # 3) docs.py passes despite broken link in committed .agent-delegate/handoffs/<sha>.md
        docs_chk = run([sys.executable, "scripts/check/docs.py"], cwd=repo)
        self.assertEqual(docs_chk.returncode, 0, docs_chk.stdout)

        # 4) review_tier.py classifies .agent-delegate/* as light
        tier_chk = run([sys.executable, "scripts/check/review_tier.py", "--files", ".agent-delegate/ledger.jsonl"], cwd=repo)
        self.assertIn("tier=light", tier_chk.stdout)

        # 5) history.py joins delegation trailer with git log cleanly
        h_stats = history.stats(ledger.entries(str(repo)), history.rework(history.commits(str(repo))))
        self.assertEqual(h_stats[0]["landed"], 1)
        self.assertEqual(h_stats[0]["needs_orchestrator"], 0)


if __name__ == "__main__":
    unittest.main()
