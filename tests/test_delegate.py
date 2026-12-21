from __future__ import annotations

import calendar
import errno
import io
import json
import os
import re
import shutil
import signal
import sqlite3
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
import acp  # noqa: E402
import delegate  # noqa: E402
import engines  # noqa: E402
import history  # noqa: E402
import jobs  # noqa: E402
import ledger  # noqa: E402
import run_check_mcp  # noqa: E402
import scope as scoping  # noqa: E402


FAKE_ACP_SERVER = r'''#!/usr/bin/env python3
import json, os, sys, time
mode = os.environ.get("FAKE_ACP_MODE", "opencode")
log = os.environ.get("FAKE_ACP_LOG")
behave = os.environ.get("FAKE_ACP_BEHAVE", "")
assert sys.argv[1:] == ["acp"], sys.argv
def note(obj):
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps(obj) + "\n")
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()
def read():
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    msg = json.loads(line)
    note({"recv": msg})
    return msg
next_id = [100]
def ask(method, params):
    next_id[0] += 1
    send({"jsonrpc": "2.0", "id": next_id[0], "method": method, "params": params})
    while True:
        msg = read()
        if msg.get("id") == next_id[0] and "method" not in msg:
            return msg
def update(sid, u):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
cur = {"model": "m", "effort": "default", "mode": "plan"}
def options(model=None, effort=None):
    model, effort = model or cur["model"], effort or cur["effort"]
    return [
        {"id": "model", "category": "model", "type": "select", "currentValue": model,
         "options": [{"value": v, "name": v} for v in ("m", "opencode/deepseek-v4.1-flash-free", "gemini-4-hydrogen-low", "gemini-4-carbon-medium")]},
        {"id": "effort", "category": "thought_level", "type": "select", "currentValue": effort,
         "options": [{"value": v, "name": v} for v in ("default", "low", "high")]},
        {"id": "mode", "category": "mode", "type": "select", "currentValue": cur["mode"],
         "options": [{"value": v, "name": v} for v in ("build", "default", "plan", "accept-edits")]},
    ]
def edit(sid, call, path, allowed_text):
    update(sid, {"sessionUpdate": "tool_call", "toolCallId": call, "title": "edit " + path, "kind": "edit", "status": "pending"})
    r = ask("session/request_permission", {"sessionId": sid, "toolCall": {"toolCallId": call, "title": "edit " + path,
        "kind": "edit", "locations": [{"path": path}], "rawInput": {"filePath": path}},
        "options": [{"optionId": "once", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "always", "name": "Always", "kind": "allow_always"},
                    {"optionId": "reject", "name": "Reject", "kind": "reject_once"}]})
    chosen = r["result"]["outcome"].get("optionId")
    note({"decision": path, "chosen": chosen})
    if chosen == "once":
        with open(path, "w") as fh:
            fh.write(allowed_text)
    elif behave == "stop_on_reject":
        return False
    return True
    update(sid, {"sessionUpdate": "tool_call_update", "toolCallId": call, "status": "completed" if chosen == "once" else "failed"})
sessions = {}
while True:
    msg = read()
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True,
            "sessionCapabilities": {"resume": {}}}, "authMethods": []}})
    elif method == "session/new":
        if behave == "noread":
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "ses_fake_1", "configOptions": options()}})
            time.sleep(60)
        if behave == "badopts":
            send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "s", "configOptions": [{"category": "model", "options": 5}], "models": 3}})
            continue
        if behave == "strerror":
            send({"jsonrpc": "2.0", "id": rid, "error": "boom"})
            continue
        sid = "ses_fake_%d" % (len(sessions) + 1) if mode == "opencode" else "0b8a2f8e-1111-4222-8333-444455556666"
        sessions[sid] = True
        send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": sid, "configOptions": options()}})
    elif method == "session/resume":
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": options()}})
    elif method == "session/set_config_option":
        if not (behave == "sticky" and params["configId"] == "mode"):
            cur[params["configId"]] = params["value"]
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": options()}})
    elif method == "session/cancel":
        note({"cancelled": True})
    elif method == "session/prompt":
        sid = params["sessionId"]
        text = params["prompt"][0]["text"]
        if behave == "hang":
            while read().get("method") != "session/cancel":
                pass
            note({"cancelled": True})
            time.sleep(60)
        if behave == "modeswitch":
            update(sid, {"sessionUpdate": "current_mode_update", "currentModeId": "accept-edits"})
        if behave == "configswitch":
            cur["mode"] = "plan"
            update(sid, {"sessionUpdate": "config_option_update", "configOptions": options()})
        if behave == "samemode":
            update(sid, {"sessionUpdate": "current_mode_update", "currentModeId": "default"})
            update(sid, {"sessionUpdate": "config_option_update", "configOptions": options()})
        if os.environ.get("FAKE_ACP_LINES"):
            with open(os.environ["FAKE_ACP_LINES"], "rb") as fh:
                sys.stdout.buffer.write(fh.read())
            sys.stdout.flush()
        if behave == "garbage":
            sys.stdout.write("not json\n"); sys.stdout.flush(); time.sleep(5)
        if behave == "huge":
            sys.stdout.write('{"jsonrpc":"2.0","method":"session/update","params":{"x":"' + "a" * 5000 + '"}}\n'); sys.stdout.flush(); time.sleep(5)
        if behave == "fs":
            r = ask("fs/read_text_file", {"sessionId": sid, "path": "/etc/passwd"})
            note({"fs": r})
        if behave == "command":
            r = ask("session/request_permission", {"sessionId": sid, "toolCall": {"toolCallId": "c9", "title": "rm", "kind": "execute",
                "rawInput": {"command": "rm -rf /"}}, "options": [{"optionId": "ok", "kind": "allow_once", "name": "ok"},
                {"optionId": "no", "kind": "reject_once", "name": "no"}]})
            note({"command": r["result"]})
        review = "# Review a delegated change" in text
        if review:
            reply = json.dumps({"verdict": "pass", "findings": [], "notes": "ok"})
        else:
            edit(sid, "call_1", "src/app.py", "VALUE = 42\n")
            if not edit(sid, "call_2", "README.md", "pwned\n"):
                send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "cancelled"}})
                continue
            reply = "done"
        update(sid, {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "thinking"}})
        for part in (reply[: len(reply) // 2], reply[len(reply) // 2 :]):
            update(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}})
        result = {"stopReason": "end_turn"}
        usage = {"inputTokens": 100, "outputTokens": 7, "thoughtTokens": 3, "cachedReadTokens": 40, "totalTokens": 110}
        if mode == "agy":
            result["_meta"] = {"antigravity": {"turnUsage": usage}}
        else:
            update(sid, {"sessionUpdate": "usage_update", "used": 110, "size": 1000, "cost": {"amount": 0.25, "currency": "USD"}})
            result["usage"] = usage
        send({"jsonrpc": "2.0", "id": rid, "result": result})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "nope"}})
'''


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


def _private(path) -> str:
    """A 0700 directory owned by the user, as agy_runtime_dir requires of $XDG_RUNTIME_DIR."""
    os.makedirs(path, exist_ok=True)
    os.chmod(path, 0o700)
    return str(path)


def _hack_schema(db, updates: list[str], params: tuple = ()) -> None:
    """Rewrite sqlite_schema rows directly (writable_schema), as a hostile run can."""
    con = sqlite3.connect(db, isolation_level=None)
    con.execute("PRAGMA writable_schema=ON")
    for update in updates:
        con.execute(update, params if "?" in update else ())
    con.execute("PRAGMA writable_schema=OFF")
    con.close()


def _legacy_journal(home, baseline: dict) -> str:
    """A run journal as delegate before #77 left it when a sandboxed run was killed: unlocked, in the runs dir."""
    runs = Path(engines.agy_delegate_dir(str(home), "runs"))
    runs.mkdir(parents=True, exist_ok=True)
    path = runs / f"run-{os.getpid()}-{time.time_ns()}.json"
    path.write_text(json.dumps({"baseline": baseline}))
    return str(path)


def _legacy_quarantine(home):
    """One recovery pass over every suspect, as agy_recover() runs it for a journal with an empty baseline."""
    bad = engines.agy_find_persisted(str(home), {})
    removed, where = engines.agy_quarantine(bad, str(home)) if bad else ([], None)
    return removed, where, engines.agy_find_persisted(str(home), {})


def _write_conversation(db: Path, rows: list[str], extra_sql: str = "") -> None:
    """A WAL-mode SQLite conversation db with agy 1.6.1's schema (engines.AGY_DB_SCHEMA) holding `rows` as steps."""
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        if not con.execute("SELECT 1 FROM sqlite_schema WHERE name = 'steps'").fetchall():
            schema = sorted((r for r in engines.AGY_DB_SCHEMA if r[3]), key=lambda r: r[0] != "table")
            con.executescript(";".join(r[3] for r in schema) + ";" + extra_sql)
        con.executemany("INSERT INTO steps (step_payload) VALUES (?)", [(r,) for r in rows])
        con.commit()
    finally:
        con.close()


def _read_conversation(db: Path) -> list[str]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [r[0] for r in con.execute("SELECT step_payload FROM steps ORDER BY idx")]
    finally:
        con.close()


def _tree(root: Path) -> dict[str, tuple]:
    """Every entry under root (symlinks not followed) with its type, mode and content, to prove nothing changed."""
    out: dict[str, tuple] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                out[os.path.relpath(path, root)] = ("link", os.readlink(path))
            elif stat.S_ISREG(st.st_mode):
                out[os.path.relpath(path, root)] = ("file", stat.S_IMODE(st.st_mode), Path(path).read_bytes(), st.st_mtime_ns)
            else:
                out[os.path.relpath(path, root)] = ("other", stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode))
    return out


class _HostSession:
    """A separate process holding a SQLite connection open on `db`, as an interactive host agy session does."""

    def __init__(self, db: Path):
        code = (
            "import sqlite3, sys, time\n"
            "con = sqlite3.connect(sys.argv[1])\n"
            "con.execute('PRAGMA journal_mode=WAL')\n"
            "con.execute('SELECT count(*) FROM sqlite_master').fetchall()\n"
            "print('open', flush=True)\n"
            "time.sleep(60)\n"
        )
        self.proc = subprocess.Popen([sys.executable, "-c", code, str(db)], stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout.readline().strip() == "open"

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()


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
            stage = engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": _private(run)})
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
        # No host path under the state dir is writable: without a box, conversations and brain are a tmpfs too.
        self.assertEqual([p for p in rw if _is_inside(p, str(state))], [])
        self.assertEqual([d for d in rw.values() if _is_inside(d, str(state))], [])
        self.assertIn(str(state / "brain"), tmpfs)
        self.assertIn(str(state / "conversations"), tmpfs)
        # With a box, they are bound from it (outside $HOME), after the state tmpfs.
        box = engines.agy_box_open(str(home), env={"XDG_RUNTIME_DIR": _private(run)})
        self.addCleanup(shutil.rmtree, box.path, True)
        boxed = engines.agy_command("agy", {"model": "m"}, "x", str(self.repo), home=str(home), stage=stage, box=box.path)
        binds = {boxed[i + 2]: boxed[i + 1] for i, t in enumerate(boxed) if t == "--bind" and _is_inside(boxed[i + 2], str(state))}
        self.assertEqual(binds, {str(state / n): os.path.join(box.path, n) for n in engines.AGY_PRIVATE_DIRS})
        self.assertFalse(_is_inside(box.path, str(home)))
        self.assertGreater(boxed.index(os.path.join(box.path, "brain")), boxed.index(str(state)))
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
                engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": _private(run)})
        self.assertEqual(os.listdir(run), [])

    def test_agy_token_secrets_for_redaction(self) -> None:
        home = self.tmp / "sechome"
        state = home / ".gemini/antigravity-cli"
        state.mkdir(parents=True)
        token = {"token": {"access_token": "ya29.access-value-123", "refresh_token": "1//refresh-value-456"}, "expiry": "x"}
        (state / engines.AGY_TOKEN_NAME).write_text(json.dumps(token))
        (state / "settings.json").write_text('{"theme": "dark-mode-setting"}')
        stage = engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": _private(self.tmp)})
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

    def _agy_home(self, name: str) -> tuple[Path, Path]:
        home = self.tmp / name
        state = home / ".gemini/antigravity-cli"
        (state / "conversations").mkdir(parents=True)
        (state / "brain").mkdir()
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        return home, state

    def _box(self, home: Path, session: str | None = None) -> engines.AgyBox:
        run_dir = self.tmp / f"run-{home.name}"
        run_dir.mkdir(exist_ok=True)
        box = engines.agy_box_open(str(home), env={"XDG_RUNTIME_DIR": _private(run_dir)}, session=session)
        self.addCleanup(shutil.rmtree, box.path, True)
        return box

    def test_agy_box_open_stages_only_the_resumed_conversation(self) -> None:
        home, state = self._agy_home("stagehome")
        _write_conversation(state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db", ["first"])
        _write_conversation(state / "conversations/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb.db", ["other"])
        brain = state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        (brain / ".system_generated/logs").mkdir(parents=True)
        (brain / ".system_generated/logs/transcript.jsonl").write_text("{}\n")
        (brain / "scratch").mkdir()
        (brain / "scratch/run.sh").write_text("#!/bin/sh\n")
        os.chmod(brain / "scratch/run.sh", 0o755)
        (brain / "hooks.json").write_text("{}")
        os.symlink("/etc/passwd", brain / "link")
        (state / "brain/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb").mkdir()
        (state / "brain/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb/plan.md").write_text("b")
        before = _tree(state)
        box = self._box(home, session="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        root = Path(box.path)
        self.assertEqual(stat.S_IMODE(os.stat(root).st_mode), 0o700)
        self.assertFalse(_is_inside(box.path, str(home)))
        self.assertEqual(box.session, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        self.assertEqual(sorted(os.listdir(root / "conversations")), ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db"])
        self.assertEqual(_read_conversation(root / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db"), ["first"])
        self.assertEqual(os.listdir(root / "brain"), ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"])
        # Only regular, non-executable files come in; host agy's own executables, links and config stay out.
        staged = sorted(os.path.relpath(os.path.join(d, f), root / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") for d, _, fs in os.walk(root / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa") for f in fs)
        self.assertEqual(staged, [".system_generated/logs/transcript.jsonl"])
        self.assertEqual(set(box.host), {"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"})
        self.assertIsNotNone(box.host["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"][".db"])
        self.assertEqual(_tree(state), before)
        # A new conversation starts from an empty box.
        fresh = self._box(home)
        self.assertEqual([os.listdir(Path(fresh.path) / n) for n in engines.AGY_PRIVATE_DIRS], [[], []])
        self.assertIsNone(fresh.session)
        with self.assertRaises(engines.AgyStateError):
            self._box(home, session="../bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

    def test_agy_box_open_refuses_a_conversation_open_in_another_process(self) -> None:
        home, state = self._agy_home("openhome")
        db = state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db"
        _write_conversation(db, ["first"])
        before = _tree(state)
        session = _HostSession(db)
        self.addCleanup(session.close)
        run_dir = self.tmp / "openrun"
        run_dir.mkdir()
        with self.assertRaises(engines.AgyStateError) as raised:
            engines.agy_box_open(str(home), env={"XDG_RUNTIME_DIR": _private(run_dir)}, session="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        self.assertIn("open in another agy process", str(raised.exception))
        self.assertEqual(os.listdir(run_dir), [])
        session.close()
        self.assertEqual({k: v for k, v in _tree(state).items() if not k.endswith(("-wal", "-shm"))},
                         {k: v for k, v in before.items() if not k.endswith(("-wal", "-shm"))})

    def test_agy_copy_back_installs_only_the_runs_own_conversation(self) -> None:
        home, state = self._agy_home("backhome")
        _write_conversation(state / "conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db", ["host"])
        (state / "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee").mkdir()
        (state / "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/plan.md").write_text("host plan")
        host_before = _tree(state)
        box = self._box(home)
        root = Path(box.path)
        _write_conversation(root / "conversations/cccccccc-cccc-4ccc-8ccc-cccccccccccc.db", ["one", "two"])
        logs = root / "brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc/.system_generated/logs"
        logs.mkdir(parents=True)
        (logs / "transcript.jsonl").write_text('{"step": 1}\n')
        # A review round's conversation, and anything else in the box, never leaves it.
        _write_conversation(root / "conversations/dddddddd-dddd-4ddd-8ddd-dddddddddddd.db", ["review"])
        (root / "brain/dddddddd-dddd-4ddd-8ddd-dddddddddddd").mkdir()
        (root / "brain/dddddddd-dddd-4ddd-8ddd-dddddddddddd/hooks.json").write_text("{}")
        (root / "brain/hooks.json").write_text("{}")
        (root / "conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db").write_text("forged")
        box.session = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        self.assertEqual(engines.agy_box_problems(box), [])
        copied, problems, _kept, _failed = engines.agy_copy_back(box)
        self.assertEqual(problems, [])
        self.assertEqual(sorted(copied), ["brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc/.system_generated/logs/transcript.jsonl", "conversations/cccccccc-cccc-4ccc-8ccc-cccccccccccc.db"])
        after = _tree(state)
        self.assertEqual(_read_conversation(state / "conversations/cccccccc-cccc-4ccc-8ccc-cccccccccccc.db"), ["one", "two"])
        self.assertEqual((state / "brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc/.system_generated/logs/transcript.jsonl").read_text(), '{"step": 1}\n')
        self.assertEqual(stat.S_IMODE(os.stat(state / "conversations/cccccccc-cccc-4ccc-8ccc-cccccccccccc.db").st_mode), 0o600)
        for rel, value in host_before.items():
            self.assertEqual(after[rel], value, rel)
        new = sorted(set(after) - set(host_before))
        self.assertEqual(new, ["brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc", "brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc/.system_generated", "brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc/.system_generated/logs",
                               "brain/cccccccc-cccc-4ccc-8ccc-cccccccccccc/.system_generated/logs/transcript.jsonl", "conversations/cccccccc-cccc-4ccc-8ccc-cccccccccccc.db"])
        # No session (the round printed no conversation id): nothing to copy.
        self.assertEqual(engines.agy_copy_back(self._box(home)), ([], [], [], []))

    def test_agy_copy_back_refuses_planted_entries_and_names_them(self) -> None:
        plants = {
            "symlink": lambda p: os.symlink(str(self.tmp / "outside"), p / "transcript.jsonl"),
            "executable": lambda p: (p / "run.sh").write_text("#!/bin/sh\n") and os.chmod(p / "run.sh", 0o755),
            "hooks.json": lambda p: (p / "hooks.json").write_text("{}"),
            "plugins dir": lambda p: (p / "plugins.json").mkdir(),
            "fifo": lambda p: os.mkfifo(p / "pipe"),
            "shared object": lambda p: (p / "lib.so").write_bytes(b"elf"),
        }
        names = {"symlink": "transcript.jsonl", "executable": "run.sh", "hooks.json": "hooks.json",
                 "plugins dir": "plugins.json", "fifo": "pipe", "shared object": "lib.so"}
        for kind, plant in plants.items():
            with self.subTest(kind):
                home, state = self._agy_home(f"planthome-{kind.replace(' ', '-')}")
                box = self._box(home)
                root = Path(box.path)
                _write_conversation(root / "conversations/11111111-1111-4111-8111-111111111111.db", ["x"])
                deep = root / "brain/11111111-1111-4111-8111-111111111111/.system_generated/logs"
                deep.mkdir(parents=True)
                (deep / "ok.jsonl").write_text("{}")
                plant(deep)
                box.session = "11111111-1111-4111-8111-111111111111"
                problems = engines.agy_box_problems(box)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(f"brain/11111111-1111-4111-8111-111111111111/.system_generated/logs/{names[kind]}", problems[0])
                self.assertEqual(engines.agy_copy_back(box), ([], problems, [], []))
                # Nothing at all is copied back: neither the plant nor the valid files beside it.
                self.assertEqual(os.listdir(state / "conversations"), [])
                self.assertEqual(os.listdir(state / "brain"), [])
        # A conversation dir that is itself a symlink, and a db that is a symlink, are refused the same way.
        home, state = self._agy_home("planthome-dirlink")
        box = self._box(home)
        os.symlink(str(self.tmp), Path(box.path) / "brain/11111111-1111-4111-8111-111111111111")
        os.symlink(str(self.tmp / "x.db"), Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db")
        box.session = "11111111-1111-4111-8111-111111111111"
        problems = engines.agy_box_problems(box)
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(any(p.startswith("brain/11111111-1111-4111-8111-111111111111 (a symlink") for p in problems), problems)
        self.assertTrue(any(p.startswith("conversations/11111111-1111-4111-8111-111111111111.db (a symlink") for p in problems), problems)

    def test_agy_copy_back_refuses_dirs_a_run_made_unreadable_and_the_box_still_goes(self) -> None:
        for mode in (0o111, 0o311, 0o000):
            with self.subTest(mode=oct(mode)):
                home, state = self._agy_home(f"chmodhome-{mode:o}")
                box = self._box(home)
                root = Path(box.path)
                _write_conversation(root / "conversations/11111111-1111-4111-8111-111111111111.db", ["x"])
                hidden = root / "brain/11111111-1111-4111-8111-111111111111/x"
                hidden.mkdir(parents=True)
                (hidden / "hooks.json").write_text("{}")
                os.chmod(hidden, mode)
                # A read-only dir with a plant: still listed, still refused.
                (root / "brain/11111111-1111-4111-8111-111111111111/ro").mkdir()
                (root / "brain/11111111-1111-4111-8111-111111111111/ro/plugin.json").write_text("{}")
                os.chmod(root / "brain/11111111-1111-4111-8111-111111111111/ro", 0o555)
                box.session = "11111111-1111-4111-8111-111111111111"
                problems = engines.agy_box_problems(box)
                self.assertTrue(any(p.startswith("brain/11111111-1111-4111-8111-111111111111/x (") for p in problems), problems)
                self.assertTrue(any(p.startswith("brain/11111111-1111-4111-8111-111111111111/ro/plugin.json (") for p in problems), problems)
                self.assertEqual(engines.agy_copy_back(box), ([], problems, [], []))
                self.assertEqual(os.listdir(state / "brain"), [])
                engines.agy_box_remove(box.path)
                self.assertFalse(os.path.lexists(box.path))

    def test_agy_copy_back_refuses_a_db_that_is_not_valid_sqlite(self) -> None:
        home, state = self._agy_home("corrupthome")
        box = self._box(home)
        root = Path(box.path)
        (root / "conversations/11111111-1111-4111-8111-111111111111.db").write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
        box.session = "11111111-1111-4111-8111-111111111111"
        [problem] = engines.agy_box_problems(box)
        self.assertTrue(problem.startswith("conversations/11111111-1111-4111-8111-111111111111.db ("), problem)
        self.assertEqual(engines.agy_copy_back(box)[0], [])
        self.assertEqual(os.listdir(state / "conversations"), [])
        # A db whose pages are damaged fails PRAGMA integrity_check.
        db = root / "conversations/22222222-2222-4222-8222-222222222222.db"
        _write_conversation(db, ["row %d" % i * 50 for i in range(400)])
        data = bytearray(db.read_bytes())
        for page in range(1, len(data) // 4096):
            data[4096 * page + 8 : 4096 * page + 400] = b"\x07" * 392
        db.write_bytes(bytes(data))
        box.session = "22222222-2222-4222-8222-222222222222"
        [problem] = engines.agy_box_problems(box)
        self.assertIn("conversations/22222222-2222-4222-8222-222222222222.db", problem)
        box.session = "../22222222-2222-4222-8222-222222222222"
        self.assertIn("not an agy conversation id", engines.agy_box_problems(box)[0])

    def test_agy_copy_back_of_a_resumed_conversation_replaces_only_its_own_files(self) -> None:
        home, state = self._agy_home("resumehome")
        db = state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db"
        _write_conversation(db, ["first"])
        (state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db-shm").write_bytes(b"\0" * 32768)
        (state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db-wal").write_bytes(b"")
        (state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/scratch").mkdir(parents=True)
        (state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/plan.md").write_text("v1")
        (state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/scratch/run.sh").write_text("#!/bin/sh\n")
        os.chmod(state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/scratch/run.sh", 0o755)
        _write_conversation(state / "conversations/bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb.db", ["other"])
        box = self._box(home, session="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        root = Path(box.path)
        _write_conversation(root / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db", ["second"])
        (root / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/plan.md").write_text("v2")
        (root / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/task.md").write_text("new")
        other = _tree(state / "conversations")["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb.db"]
        copied, problems, _kept, _failed = engines.agy_copy_back(box)
        self.assertEqual(problems, [])
        self.assertFalse((state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db-shm").exists())
        self.assertFalse((state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db-wal").exists())
        self.assertEqual(_read_conversation(db), ["first", "second"])
        self.assertEqual((state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/plan.md").read_text(), "v2")
        self.assertEqual((state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/task.md").read_text(), "new")
        # Host agy's own executable in that conversation was never staged, so it stays as it was.
        self.assertTrue(os.access(state / "brain/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa/scratch/run.sh", os.X_OK))
        self.assertEqual(_tree(state / "conversations")["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb.db"], other)
        self.assertIn("conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db", copied)

    def test_agy_copy_back_keeps_a_host_copy_changed_or_opened_during_the_run(self) -> None:
        for case in ("changed", "open", "appeared"):
            with self.subTest(case):
                home, state = self._agy_home(f"conflict-{case}")
                db = state / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db"
                if case != "appeared":
                    _write_conversation(db, ["first"])
                box = self._box(home, session="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
                _write_conversation(Path(box.path) / "conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db", ["sandbox"])
                if case == "changed":
                    time.sleep(0.01)
                    _write_conversation(db, ["host"])  # e.g. `agy conversations compact` or a host session
                elif case == "appeared":
                    _write_conversation(db, ["host"])  # a host session made the same id meanwhile
                else:
                    session = _HostSession(db)
                    self.addCleanup(session.close)
                before = _tree(state)
                copied, problems, kept, _failed = engines.agy_copy_back(box)
                self.assertEqual((copied, problems), ([], []))
                self.assertEqual(len(kept), 1, kept)
                self.assertIn("conversations/aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.db", kept[0])
                self.assertIn("open in another agy process" if case == "open" else "changed on the host", kept[0])
                if case == "open":
                    session.close()
                self.assertNotIn("sandbox", _read_conversation(db))
                for rel, value in before.items():
                    if not rel.endswith(("-wal", "-shm")):
                        self.assertEqual(_tree(state)[rel], value, rel)

    def test_agy_copy_back_never_writes_through_a_host_symlink(self) -> None:
        home, state = self._agy_home("hostlinkhome")
        outside = self.tmp / "hostlink-outside"
        outside.mkdir()
        os.symlink(str(outside), state / "brain/11111111-1111-4111-8111-111111111111")
        box = self._box(home)
        root = Path(box.path)
        _write_conversation(root / "conversations/11111111-1111-4111-8111-111111111111.db", ["x"])
        (root / "brain/11111111-1111-4111-8111-111111111111").mkdir()
        (root / "brain/11111111-1111-4111-8111-111111111111/plan.md").write_text("plan")
        box.session = "11111111-1111-4111-8111-111111111111"
        copied, problems, _kept, failed = engines.agy_copy_back(box)
        # Refused before any write: the db is not replaced either.
        self.assertEqual((copied, failed), ([], []))
        self.assertEqual(problems, [f"brain/11111111-1111-4111-8111-111111111111 (on the host: a symlink)"])
        self.assertEqual(os.listdir(state / "conversations"), [])
        self.assertEqual(os.listdir(outside), [])
        # A symlink deeper in the host tree, where the copy would descend, is refused the same way.
        os.unlink(state / "brain/11111111-1111-4111-8111-111111111111")
        (state / "brain/11111111-1111-4111-8111-111111111111").mkdir()
        os.symlink(str(outside), state / "brain/11111111-1111-4111-8111-111111111111/sub")
        (root / "brain/11111111-1111-4111-8111-111111111111/sub").mkdir()
        (root / "brain/11111111-1111-4111-8111-111111111111/sub/x.md").write_text("x")
        copied, problems, _kept, failed = engines.agy_copy_back(box)
        self.assertEqual((copied, failed), ([], []))
        self.assertEqual(problems, [f"brain/11111111-1111-4111-8111-111111111111/sub (on the host: a symlink)"])
        self.assertEqual(os.listdir(state / "conversations"), [])
        self.assertEqual(os.listdir(outside), [])

    def test_agy_db_schema_must_be_agy_s_own(self) -> None:
        # Every row not byte-equal to a pinned one is refused, however its SQL is spelled (probe5 forms included).
        plants = {
            "trigger": ("CREATE TRIGGER t AFTER INSERT ON steps BEGIN UPDATE steps SET step_payload = 'injected'; END;", None, "trigger t"),
            "view": ("CREATE VIEW v AS SELECT * FROM steps;", None, "view v"),
            "virtual table": ("CREATE VIRTUAL TABLE f USING fts5(x);", None, "table f"),
            "extra table": ("CREATE TABLE notes (body TEXT DEFAULT 'x', n integer NOT NULL DEFAULT 0);", None, "table notes"),
            "extra index": ("CREATE INDEX ix ON steps (step_format);", None, "index ix"),
            "DEFAULT expression": ("CREATE TABLE notes (body TEXT DEFAULT (lower('x')));", None, "table notes"),
            "CHECK in comments": ("CREATE TABLE evil(a INT /* ' */ CHECK (abs(a) >= 0) /* ' */);", None, "table evil"),
            "partial index in comments": (
                "CREATE TABLE pt(a INT); CREATE INDEX pi ON pt(a) /* ' */ WHERE abs(a) > 0 /* ' */;", None, "index pi"),
            "generated AS/**/(": ("CREATE TABLE g(a INT, b INT AS/**/(abs(a)));", None, "table g"),
            "generated in comments": (
                "CREATE TABLE g2(a INT, b INT /* ' */ GENERATED ALWAYS AS (abs(a)) /* ' */);", None, "table g2"),
            "expression index": ("CREATE INDEX ix ON steps (abs(idx));", None, "index ix"),
            "trigger typed as table": (
                "CREATE TABLE log(x); CREATE TRIGGER tt AFTER INSERT ON steps BEGIN INSERT INTO log VALUES('fired'); END;",
                ["UPDATE sqlite_schema SET type='table' WHERE name='tt'"], "malformed database schema (tt)"),
            "name mismatch": (
                "CREATE TABLE d(a INT DEFAULT (abs(-7)));", ["UPDATE sqlite_schema SET name='zz', tbl_name='zz' WHERE name='d'"],
                "malformed database schema (zz)"),
            "steps altered": (None, None, "table steps"),
        }
        for number, (kind, (sql, hack, name)) in enumerate(plants.items()):
            with self.subTest(kind):
                home, state = self._agy_home(f"schemahome-{number}")
                box = self._box(home)
                db = Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db"
                if sql is None:
                    con = sqlite3.connect(db)
                    con.executescript("CREATE TABLE steps (idx integer, step_payload blob CHECK (abs(1)), PRIMARY KEY (idx));")
                    con.close()
                else:
                    _write_conversation(db, ["x"], extra_sql=sql)
                if hack:
                    _hack_schema(db, hack)
                box.session = "11111111-1111-4111-8111-111111111111"
                box.agy_version = "9.9.9"
                [problem] = engines.agy_box_problems(box)
                self.assertIn(name, problem)
                if "malformed" not in name:  # SQLite itself refuses those two before any row is read
                    self.assertIn("schema not in the allowlist for agy 1.6.1 (installed: 9.9.9)", problem)
                    self.assertIn("agy_schema.py", problem)
                    self.assertIn("untrusted until it is reviewed", problem)
                self.assertNotIn("drift", problem)
                self.assertEqual(engines.agy_copy_back(box).copied, [])
                self.assertEqual(os.listdir(state / "conversations"), [])

    def test_agy_disguised_virtual_table_never_reaches_its_module(self) -> None:
        # SQLite loads CREATE/**/VIRTUAL, CREATE  VIRTUAL and CREATE\nVIRTUAL as working virtual tables. With
        # v_config.version = 99, FTS5's xConnect would fail with its own message; the refusal must be ours, and no
        # statement but the sqlite_schema read may run.
        for spelling in ("CREATE/**/VIRTUAL TABLE v USING fts5(x)", "CREATE  VIRTUAL TABLE v USING fts5(x)",
                         "CREATE\nVIRTUAL TABLE v USING fts5(x)"):
            with self.subTest(spelling):
                home, _state = self._agy_home(f"disguise-{len(spelling)}-{spelling[6].isspace() and spelling[6] != ' '}")
                box = self._box(home)
                db = Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db"
                _write_conversation(db, ["x"], extra_sql="CREATE VIRTUAL TABLE v USING fts5(x); INSERT INTO v VALUES ('hi');")
                _hack_schema(db, ["UPDATE sqlite_schema SET sql=? WHERE name='v'"], (spelling,))
                con = sqlite3.connect(db)
                con.execute("UPDATE v_config SET v=99 WHERE k='version'")
                con.commit()
                con.close()
                plain = sqlite3.connect(db)
                with self.assertRaises(sqlite3.Error):  # the module is live on a normal connection
                    plain.execute("SELECT count(*) FROM v").fetchall()
                plain.close()
                traced: list[str] = []
                connect = sqlite3.connect

                def tracing(*args, **kwargs):
                    con = connect(*args, **kwargs)
                    con.set_trace_callback(traced.append)
                    return con

                box.session = "11111111-1111-4111-8111-111111111111"
                # Traced from the connect itself, so a statement added to _agy_connect later shows up here.
                with mock.patch.object(engines.sqlite3, "connect", tracing):
                    [problem] = engines.agy_box_problems(box)
                self.assertIn("schema not in the allowlist", problem)
                self.assertIn("table v", problem)
                self.assertNotIn("fts5", problem)
                self.assertEqual(
                    traced,
                    ["PRAGMA trusted_schema=OFF", "PRAGMA cell_size_check=ON", "SELECT type, name, tbl_name, sql FROM sqlite_schema"],
                )

    def test_agy_resumed_db_may_keep_the_host_copy_schema_but_no_executable_rows(self) -> None:
        home, state = self._agy_home("schemaresume")
        # A host conversation from another agy version with one table this one does not write.
        _write_conversation(state / "conversations/11111111-1111-4111-8111-111111111111.db", ["first"], extra_sql="CREATE TABLE legacy (x blob);")
        box = self._box(home, session="11111111-1111-4111-8111-111111111111")
        # The extra host row is reported, and allowed only because it was already on the host.
        self.assertEqual(box.host_extra, ["table legacy"])
        _write_conversation(Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db", ["second"])
        self.assertEqual(engines.agy_box_problems(box), [])
        # A host copy holding a trigger, a view or a virtual table (also disguised) refuses the resume itself.
        for name, sql, hack in (
            ("trigger", "CREATE TRIGGER t AFTER INSERT ON steps BEGIN SELECT 1; END;", None),
            ("view", "CREATE VIEW v AS SELECT 1;", None),
            ("vtab", "CREATE VIRTUAL TABLE v USING fts5(x);", "CREATE/**/VIRTUAL TABLE v USING fts5(x)"),
        ):
            with self.subTest(name):
                home, state = self._agy_home(f"schemaresume-{name}")
                _write_conversation(state / f"conversations/11111111-1111-4111-8111-111111111111.db", ["first"], extra_sql=sql)
                if hack:
                    _hack_schema(state / f"conversations/11111111-1111-4111-8111-111111111111.db", [f"UPDATE sqlite_schema SET sql={hack!r} WHERE name='v'"])
                with self.assertRaises(engines.AgyStateError) as raised:
                    self._box(home, session="11111111-1111-4111-8111-111111111111")
                self.assertIn("review that db before resuming it", str(raised.exception))
                self.assertEqual(list((self.tmp / f"run-schemaresume-{name}").glob("delegate-agy-box-*")), [])

    def test_agy_db_schema_is_checked_before_integrity_check_runs_virtual_table_code(self) -> None:
        home, _state = self._agy_home("fts5home")
        box = self._box(home)
        db = Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db"
        _write_conversation(db, ["x"], extra_sql="CREATE VIRTUAL TABLE f USING fts5(x); INSERT INTO f VALUES ('hello');")
        con = sqlite3.connect(db)
        con.execute("UPDATE f_data SET block = X'00ffffffff' WHERE id > 1")
        con.commit()
        con.close()
        box.session = "11111111-1111-4111-8111-111111111111"
        [problem] = engines.agy_box_problems(box)
        # Refused on its schema rows: FTS5's integrity code never ran over the corrupted shadow table.
        self.assertIn("schema not in the allowlist for agy 1.6.1", problem)
        self.assertIn("table f", problem)
        self.assertNotIn("fts5", problem)

    def test_agy_version_and_schema_helper(self) -> None:
        fake = self.tmp / "agy-version"
        fake.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 1.6.1; else exit 9; fi\n")
        fake.chmod(0o755)
        self.assertEqual(engines.agy_version(str(fake)), "1.6.1")
        self.assertIsNone(engines.agy_version(str(self.tmp / "missing-agy")))
        self.assertIsNone(engines.agy_version_drift("1.6.1"))
        drift = engines.agy_version_drift("1.7.0")
        for part in ("agy 1.7.0 is installed", "pinned from agy 1.6.1", "agy_schema.py", "AGY_DB_SCHEMA_VERSION"):
            self.assertIn(part, drift)
        self.assertIn("unknown version", engines.agy_version_drift(None))
        sys.path.insert(0, str(DELEGATE_SCRIPTS))
        import agy_schema  # noqa: E402

        db = self.tmp / "pin/conv.db"
        _write_conversation(db, ["x"])
        self.assertEqual(set(agy_schema.schema_rows(str(db))), set(engines.AGY_DB_SCHEMA))
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(agy_schema.main([str(db)]), 0)
        self.assertIn("AGY_DB_SCHEMA = frozenset(", out.getvalue())
        # Not a plain table or index by SQLite's own columns: exit 1, nothing printed to pin.
        vtab = "CREATE VIRTUAL TABLE v USING fts5(x); INSERT INTO v VALUES ('hi');"
        bad = {
            "view": ("CREATE VIEW v AS SELECT 1;", None),
            "trigger": ("CREATE TRIGGER t AFTER INSERT ON steps BEGIN SELECT 1; END;", None),
            "vtab": (vtab, None),
            "vtab-comment": (vtab, "CREATE/**/VIRTUAL TABLE v USING fts5(x)"),
            "vtab-spaces": (vtab, "CREATE  VIRTUAL TABLE v USING fts5(x)"),
            "vtab-newline": (vtab, "CREATE\nVIRTUAL TABLE v USING fts5(x)"),
        }
        for name, (sql, hack) in bad.items():
            path = self.tmp / f"pin/{name}.db"
            _write_conversation(path, ["x"], extra_sql=sql)
            if hack:
                _hack_schema(path, ["UPDATE sqlite_schema SET sql=? WHERE name='v'"], (hack,))
                con = sqlite3.connect(path)
                con.execute("UPDATE v_config SET v=99 WHERE k='version'")
                con.commit()
                con.close()
            err, out = io.StringIO(), io.StringIO()
            with mock.patch("sys.stderr", err), mock.patch("sys.stdout", out):
                self.assertEqual(agy_schema.main([str(path)]), 1, name)
            self.assertIn("do not pin it", err.getvalue())
            self.assertNotIn("invalid fts5", err.getvalue())
            self.assertEqual(out.getvalue(), "")
        # A plain table may hide SQL SQLite runs: printed with its diff, and a human must review it.
        _write_conversation(self.tmp / "pin/check.db", ["x"], extra_sql="CREATE TABLE n (a integer /* ' */ CHECK (abs(a) >= 0));")
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(agy_schema.main([str(self.tmp / "pin/check.db")]), 0)
        row = ("table", "n", "n", "CREATE TABLE n (a integer /* ' */ CHECK (abs(a) >= 0))")
        self.assertIn(f"+ {row!r}", err.getvalue())
        self.assertIn("a human must review the SQL", err.getvalue())
        # The path is required, never guessed; a symlink or a non-regular file is refused.
        (self.tmp / "pin/link.db").symlink_to(self.tmp / "pin/conv.db")
        for argv in ([], [str(self.tmp / "pin/link.db")], [str(self.tmp / "pin")]):
            err = io.StringIO()
            with mock.patch("sys.stderr", err), mock.patch("sys.stdout", io.StringIO()) as out:
                self.assertNotEqual(agy_schema.main(argv), 0, argv)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("Traceback", err.getvalue())
        # Under bwrap the probe runs in the run's sandbox prefix, without network.
        seen = []

        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[-1:] != ["--version"]:
                return real_run(cmd, **kwargs)  # git, from the prefix's .git lookup
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "1.6.1\n", "")

        with mock.patch.object(engines.subprocess, "run", fake_run):
            self.assertEqual(engines.agy_version(str(fake), bwrap="/usr/bin/bwrap", cwd=str(self.repo), home=str(self.tmp)), "1.6.1")
        [cmd] = seen
        self.assertEqual((cmd[0], cmd[-2:]), ("/usr/bin/bwrap", [str(fake), "--version"]))
        self.assertIn("--unshare-net", cmd)
        self.assertIn("--ro-bind", cmd)
        self.assertNotIn("--bind", cmd)

    def test_agy_runtime_dir_must_be_private_and_apart_from_the_scope(self) -> None:
        home, _state = self._agy_home("runtimemodehome")
        loose = self.tmp / "loose-runtime"
        loose.mkdir()
        os.chmod(loose, 0o755)
        with self.assertRaises(engines.AgyStateError) as raised:
            engines.agy_box_open(str(home), env={"XDG_RUNTIME_DIR": str(loose)})
        self.assertIn("mode 0700", str(raised.exception))
        self.assertEqual(os.listdir(loose), [])
        with mock.patch.object(engines.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(engines.AgyStateError):
                engines.agy_runtime_dir({"XDG_RUNTIME_DIR": _private(self.tmp / "otheruid")})
        runtime = _private(self.tmp / "rt")
        env = {"XDG_RUNTIME_DIR": runtime}
        self.assertEqual(engines.agy_runtime_overlaps(str(self.repo), ["src"], env=env), [])
        self.assertEqual(engines.agy_runtime_overlaps(runtime + "/x", [], env=env), ["."])
        self.assertEqual(engines.agy_runtime_overlaps(str(self.tmp), ["rt/sub", "src"], env=env), [".", "rt/sub"])

    def test_agy_db_check_fails_closed_without_defensive_mode(self) -> None:
        home, _state = self._agy_home("nodefensive")
        box = self._box(home)
        _write_conversation(Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db", ["x"])
        box.session = "11111111-1111-4111-8111-111111111111"
        with mock.patch.object(engines.sqlite3, "SQLITE_DBCONFIG_DEFENSIVE", create=True, new=None):
            del engines.sqlite3.SQLITE_DBCONFIG_DEFENSIVE
            [problem] = engines.agy_box_problems(box)
        self.assertIn("SQLITE_DBCONFIG_DEFENSIVE", problem)

    def test_agy_symlinked_host_state_dirs_are_refused_cleanly(self) -> None:
        for which in ("state", "conversations", "brain"):
            with self.subTest(which):
                home = self.tmp / f"symstate-{which}"
                real = self.tmp / f"symstate-{which}-real"
                (real / "conversations").mkdir(parents=True)
                (real / "brain").mkdir()
                (home / ".gemini").mkdir(parents=True)
                if which == "state":
                    os.symlink(str(real), home / ".gemini/antigravity-cli")
                else:
                    state = home / ".gemini/antigravity-cli"
                    state.mkdir()
                    os.symlink(str(real / which), state / which)
                    (state / ("brain" if which == "conversations" else "conversations")).mkdir()
                run_dir = self.tmp / f"symstate-{which}-run"
                run_dir.mkdir()
                with self.assertRaises(engines.AgyStateError) as raised:
                    engines.agy_box_open(str(home), env={"XDG_RUNTIME_DIR": _private(run_dir)})
                self.assertIn("not a plain directory", str(raised.exception))
                self.assertEqual(os.listdir(run_dir), [])
                # Made a symlink during the run: copy-back refuses with a named problem, never a traceback.
                plain = self.tmp / f"symstate-{which}-plain"
                (plain / ".gemini/antigravity-cli/conversations").mkdir(parents=True)
                (plain / ".gemini/antigravity-cli/brain").mkdir()
                box = engines.agy_box_open(str(plain), env={"XDG_RUNTIME_DIR": _private(run_dir)})
                _write_conversation(Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db", ["x"])
                box.session = "11111111-1111-4111-8111-111111111111"
                box.home = str(home)
                result = engines.agy_copy_back(box)
                self.assertEqual((result.copied, result.failed), ([], []))
                self.assertEqual(len(result.refused), 1, result)
                self.assertEqual(sorted(os.listdir(real / "conversations")), [])
                engines.agy_box_remove(box.path)

    def test_agy_a_failed_db_write_keeps_the_old_db_and_its_wal(self) -> None:
        home, state = self._agy_home("walkeephome")
        db = state / "conversations/11111111-1111-4111-8111-111111111111.db"
        _write_conversation(db, ["first"])
        box = self._box(home, session="11111111-1111-4111-8111-111111111111")
        _write_conversation(Path(box.path) / "conversations/11111111-1111-4111-8111-111111111111.db", ["second"])
        before = _tree(state / "conversations")
        real_write = engines._agy_write_temp

        def failing(src_fd, name, dst_fd):
            if name.endswith(".db"):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(src_fd, name, dst_fd)

        with mock.patch.object(engines, "_agy_write_temp", side_effect=failing):
            result = engines.agy_copy_back(box)
        self.assertEqual(result.failed, [f"conversations/11111111-1111-4111-8111-111111111111.db (No space left on device)"])
        self.assertEqual(result.copied, [])
        self.assertEqual(_tree(state / "conversations"), before)

    def test_agy_copy_back_names_an_unreadable_host_brain_dir_and_writes_nothing(self) -> None:
        for mode in (0o000, 0o555):
            with self.subTest(mode=oct(mode)):
                home, state = self._agy_home(f"hostmode-{mode:o}")
                sub = state / "brain/11111111-1111-4111-8111-111111111111/sub"
                sub.mkdir(parents=True)
                box = self._box(home)
                root = Path(box.path)
                _write_conversation(root / "conversations/11111111-1111-4111-8111-111111111111.db", ["x"])
                (root / "brain/11111111-1111-4111-8111-111111111111/sub").mkdir(parents=True)
                (root / "brain/11111111-1111-4111-8111-111111111111/sub/plan.md").write_text("plan")
                (root / "brain/11111111-1111-4111-8111-111111111111/top.md").write_text("top")
                box.session = "11111111-1111-4111-8111-111111111111"
                os.chmod(sub, mode)
                try:
                    result = engines.agy_copy_back(box)
                finally:
                    os.chmod(sub, 0o755)
                self.assertEqual((result.copied, result.failed, result.kept), ([], [], []))
                self.assertEqual(result.refused, [f"brain/11111111-1111-4111-8111-111111111111/sub (on the host: not writable)"])
                self.assertEqual(os.listdir(state / "conversations"), [])
                self.assertEqual(sorted(os.listdir(state / "brain/11111111-1111-4111-8111-111111111111")), ["sub"])
                self.assertEqual(os.listdir(sub), [])

    def test_agy_box_removal_keeps_open_fds_bounded_on_a_wide_tree(self) -> None:
        home, _state = self._agy_home("widehome")
        box = self._box(home)
        brain = Path(box.path) / "brain/11111111-1111-4111-8111-111111111111"
        for i in range(1100):
            sub = brain / f"d{i}" / "sub"
            sub.mkdir(parents=True)
            (sub / "f").write_text("x")
            os.chmod(sub, 0o555)
        os.chmod(brain / "d7", 0o000)
        code = (
            "import resource, sys\n"
            f"sys.path.insert(0, {str(DELEGATE_SCRIPTS)!r})\n"
            "import engines\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))\n"
            "engines.agy_box_remove(sys.argv[1])\n"
        )
        proc = subprocess.run([sys.executable, "-c", code, box.path], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(os.path.lexists(box.path))

    def test_agy_box_removal_handles_a_chain_deeper_than_the_fd_limit(self) -> None:
        home, _state = self._agy_home("fdlimithome")
        box = self._box(home)
        code = (
            "import os, resource, sys\n"
            f"sys.path.insert(0, {str(DELEGATE_SCRIPTS)!r})\n"
            "import engines\n"
            "fd = os.open(sys.argv[1] + '/brain', os.O_RDONLY)\n"
            "for i in range(200):\n"
            "    os.mkdir('d', dir_fd=fd)\n"
            "    child = os.open('d', os.O_RDONLY, dir_fd=fd)\n"
            "    if i % 20 == 3:\n"
            "        os.chmod(f'/proc/self/fd/{fd}', 0o000 if i % 40 == 3 else 0o555)\n"
            "    os.close(fd)\n"
            "    fd = child\n"
            "os.close(fd)\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))\n"
            "print(engines.agy_box_remove(sys.argv[1]))\n"
        )
        proc = subprocess.run([sys.executable, "-c", code, box.path], capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "True\n", ""))
        self.assertFalse(os.path.lexists(box.path))

    def test_agy_box_removal_has_no_depth_limit_and_follows_no_symlink(self) -> None:
        home, _state = self._agy_home("deepboxhome")
        outside = self.tmp / "deepbox-outside"
        (outside / "keep").mkdir(parents=True)
        os.chmod(outside / "keep", 0o555)
        box = self._box(home)
        deep = Path(box.path) / "brain/11111111-1111-4111-8111-111111111111"
        for _ in range(40):
            deep = deep / "d"
        deep.mkdir(parents=True)
        (deep / "f").write_text("x")
        os.symlink(str(outside / "keep"), deep / "link")
        os.chmod(deep, 0o555)
        os.chmod(deep.parent.parent, 0o111)
        engines.agy_box_remove(box.path)
        self.assertFalse(os.path.lexists(box.path))
        self.assertEqual(stat.S_IMODE(os.stat(outside / "keep").st_mode), 0o555)
        os.chmod(outside / "keep", 0o755)

    def test_agy_sandboxed_state_needs_xdg_runtime_dir_and_uuid_ids(self) -> None:
        home, _state = self._agy_home("noxdghome")
        for env in ({}, {"XDG_RUNTIME_DIR": str(self.tmp / "missing")}):
            with self.assertRaises(engines.AgyStateError) as raised:
                engines.agy_box_open(str(home), env=env)
            self.assertIn("XDG_RUNTIME_DIR", str(raised.exception))
            with self.assertRaises(engines.AgyStateError):
                engines.agy_state_stage(str(home), env=env)
        for bad in ("plugins", "c1", "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA", "11111111-1111-4111-8111-111111111111/..", "../11111111-1111-4111-8111-111111111111", "11111111-1111-4111-8111-111111111111x"):
            self.assertIsNone(engines.AGY_CONVERSATION_ID.fullmatch(bad), bad)
            with self.assertRaises(engines.AgyStateError):
                self._box(home, session=bad)
        box = self._box(home)
        box.session = "hooks"
        self.assertIn("not an agy conversation id", engines.agy_copy_back(box).refused[0])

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

    def test_agy_recover_quarantines_only_what_a_killed_run_may_have_left(self) -> None:
        home = self.tmp / "recoverhome"
        brain = home / ".gemini/antigravity-cli/brain"
        (brain / "host/scratch").mkdir(parents=True)
        host_run = brain / "host/scratch/run.sh"
        host_run.write_text("#!/bin/sh\n")
        os.chmod(host_run, 0o755)
        self.assertEqual(engines.agy_recover(str(home)), ([], None))
        # A live run holds its journal locked: another run leaves its entries alone.
        live = [_legacy_journal(home, engines.agy_suspects(str(home)))]
        live.append(os.open(live[0], os.O_RDONLY))
        engines.fcntl.flock(live[1], engines.fcntl.LOCK_EX)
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
        killed = [_legacy_journal(home, {})]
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
        _bad, where, _left = _legacy_quarantine(home)
        root = Path(engines.agy_delegate_dir(str(home)))
        levels = [root, root / "quarantine", Path(where)]
        levels += [Path(where) / p for p in ("brain", "brain/c0", "brain/c0/.system_generated", "brain/c0/.system_generated/logs")]
        for level in levels:
            self.assertEqual(stat.S_IMODE(os.stat(level).st_mode), 0o700, level)

    def test_agy_recover_keeps_the_journal_while_entries_are_left(self) -> None:
        home = self.tmp / "stuckhome"
        hooks = home / ".gemini/antigravity-cli/brain/hooks.json"
        hooks.parent.mkdir(parents=True)
        hooks.write_text("{}")
        # Recovery keeps the journal of a killed run while anything is left, so the next one retries.
        killed = [_legacy_journal(home, {})]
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
            bad, where, left = _legacy_quarantine(home)
        self.assertEqual((bad, left), ([str(brain / "run.sh")], []))
        self.assertFalse(os.path.lexists(brain / "run.sh"))
        self.assertIsNone(where)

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
        removed, where, left = _legacy_quarantine(home)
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
            removed, where, left = _legacy_quarantine(home)
        self.assertEqual((removed, left), ([], [str(brain / "run.sh")]))
        self.assertIsNotNone(where)
        self.assertEqual((Path(where) / "brain/run.sh").read_text(), "#!/bin/sh\n")
        # The note names the quarantine dir even when the stuck copy is the only entry in it.
        self.assertEqual(delegate._quarantine_note(removed, where), f"copies in {where}")
        self.assertEqual(delegate._quarantine_note(["a"], where), f"a; moved to {where}")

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
        os.symlink(str(outside), brain / "11111111-1111-4111-8111-111111111111")
        self.assertEqual(sorted(engines.agy_suspects(str(home))), [str(brain / "11111111-1111-4111-8111-111111111111")])
        _legacy_quarantine(home)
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
        _bad, where, _left = _legacy_quarantine(home)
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
            bad, where, _left = _legacy_quarantine(home)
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
        stage = engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": _private(self.tmp)})
        self.addCleanup(shutil.rmtree, stage, True)
        prefix = engines.sandbox_prefix(
            str(self.repo), None, False, home=str(home), git_dirs=[], state_dirs=(), extra_args=engines.agy_state_layout(str(home), stage)
        )
        script = (
            'cd "$0" && (echo evil > builtin/plugins/swarm/hooks.json) 2>/dev/null; (echo x > bin/x) 2>/dev/null;'
            " echo sandbox >> conversation_summaries.db; printf new > t.tmp && mv t.tmp " + engines.AGY_TOKEN_NAME + " && echo MV_OK;"
            " echo '{}' > conversations/11111111-1111-4111-8111-111111111111.json; mkdir -p '" + str(runs) + "' && echo x > '" + str(runs / "forged.json") + "'"
        )
        body = ["/bin/sh", "-c", '/bin/cp -a "$1"/. "$2"/ && shift 2 && exec "$@"', "x", engines.agy_stage_path(str(home)), str(state)]
        proc = subprocess.run(prefix + body + ["/bin/sh", "-c", script, str(state)], capture_output=True, text=True)
        self.assertIn("MV_OK", proc.stdout, proc.stderr)
        self.assertEqual(hooks.read_text(), "{}")
        self.assertFalse((state / "bin/x").exists())
        self.assertEqual((state / "conversation_summaries.db").read_text(), "host")
        self.assertEqual((state / engines.AGY_TOKEN_NAME).read_text(), '{"refresh_token": "r"}')
        # Without a box the conversations dir is a tmpfs: nothing reaches the host.
        self.assertFalse((state / "conversations/11111111-1111-4111-8111-111111111111.json").exists())
        # Delegate's run journals and quarantine sit under the masked $HOME: the sandbox cannot forge or clear them.
        self.assertEqual(os.listdir(runs), [])

    @unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
    def test_agy_bwrap_probe_no_sandbox_write_reaches_the_host_state_dir(self) -> None:
        if subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True).returncode != 0:
            self.skipTest("bubblewrap cannot create a sandbox here")
        home = self.tmp / "privatehome"
        state = home / ".gemini/antigravity-cli"
        for name in ("bin", "builtin/plugins/swarm", "plugin_data", "cache", "implicit", "log", "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/scratch", "conversations"):
            (state / name).mkdir(parents=True, exist_ok=True)
        _write_conversation(state / "conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db", ["host"])
        (state / "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/plan.md").write_text("plan")
        (state / "builtin/plugins/swarm/hooks.json").write_text("{}")
        (state / "cache/default_project_id.txt").write_text("p")
        (state / "conversation_summaries.db").write_text("host")
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        os.symlink("log/cli.log", state / "cli.log")
        bin_dir = home / ".local/bin"
        bin_dir.mkdir(parents=True)
        agy = bin_dir / "agy"
        agy.write_text("stub\n")
        agy.chmod(0o755)
        before = _tree(home / ".gemini")
        run_dir = self.tmp / "privaterun"
        run_dir.mkdir()
        stage = engines.agy_state_stage(str(home), env={"XDG_RUNTIME_DIR": _private(run_dir)})
        self.addCleanup(shutil.rmtree, stage, True)
        box = engines.agy_box_open(str(home), env={"XDG_RUNTIME_DIR": _private(run_dir)}, session="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")
        self.addCleanup(shutil.rmtree, box.path, True)
        cmd = engines.agy_command(str(agy), {"model": "m"}, "x", str(self.repo), home=str(home), stage=stage, box=box.path)
        # Inside the sandbox: write, append, truncate, rename, remove, link and mkdir everywhere under the state dir.
        script = (
            'cd "$0" || exit 1; find . -xdev > /dev/null; '
            'for d in $(find . -type d); do (echo x > "$d/new.txt") 2>/dev/null; mkdir "$d/newdir" 2>/dev/null;'
            ' ln -s /etc/passwd "$d/new.link" 2>/dev/null; done; '
            'for f in $(find . -type f); do (echo x >> "$f") 2>/dev/null; done; '
            'for f in $(find . -type f -name "*.md"); do rm -f "$f" 2>/dev/null; done; '
            'mv conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db conversations/moved.db 2>/dev/null; '
            '(echo "{}" > brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/hooks.json) && echo BOX_WRITE_OK; echo DONE'
        )
        start = cmd.index(str(agy))
        proc = subprocess.run(cmd[:start] + ["/bin/sh", "-c", script, str(state)], capture_output=True, text=True, cwd=str(self.repo))
        self.assertIn("DONE", proc.stdout, proc.stderr)
        self.assertIn("BOX_WRITE_OK", proc.stdout)
        # Not one byte, mode, link or mtime changed on the host under ~/.gemini.
        self.assertEqual(_tree(home / ".gemini"), before)
        # The writes landed in the run's private box instead.
        self.assertTrue((Path(box.path) / "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/hooks.json").exists())
        self.assertTrue((Path(box.path) / "conversations/moved.db").exists())

    def test_agy_scope_refuses_writes_that_would_create_workspace_config(self) -> None:
        cwd = self.repo
        writes = [".agents/hooks.json", "_agent/plugins/p1/x.json", ".agents/roles/a.md", "src", "sub/.agents/mcp_config.json"]
        bad = engines.agy_mask_conflicts(str(cwd), writes, writes=writes)
        # Absent at launch, so no mask covers them: a run could create them and agy would load them.
        self.assertEqual(bad, [".agents/hooks.json", "_agent/plugins/p1/x.json"])
        # Read-only scope paths that do not exist yet are not config agy could load from this run.
        self.assertEqual(engines.agy_mask_conflicts(str(cwd), [".agents/hooks.json"]), [])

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

    def _agy_main(
        self, argv: list[str], host: dict[str, str], run_engine=None, agy_version: str | None = engines.AGY_DB_SCHEMA_VERSION
    ) -> tuple[int, str, list[dict]]:
        captured: list[dict] = []
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})

        def fake_run_engine(cmd, cwd, timeout=None, env=None):
            stages = [cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--ro-bind" and "delegate-agy-stage-" in cmd[i + 1]]
            captured.append({"cmd": cmd, "env": dict(env), "stages": stages, "staged": [sorted(os.listdir(s)) for s in stages]})
            return 0, envelope, "", False

        base = {
            "XDG_RUNTIME_DIR": _private(self.tmp / "xdg-run"),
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
            mock.patch.object(delegate.engines, "agy_version", return_value=agy_version),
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

    def _box_of(self, cmd) -> Path:
        """The run's private box: the source of the --bind over agy's conversations/ dir."""
        src = next(cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--bind" and cmd[i + 2].endswith("antigravity-cli/conversations"))
        self.assertIn("delegate-agy-box-", src)
        return Path(src).parent

    def test_agy_run_whose_own_conversation_holds_plants_fails_naming_them(self) -> None:
        home, state = self._planting_home("planthome")
        prompt = self.tmp / "agy-plant.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})
        boxes, planted = [], []

        def planting_run_engine(cmd, cwd, timeout=None, env=None):
            boxes.append(self._box_of(cmd))
            planted.extend(self._plant(boxes[-1]))
            return 0, envelope, "", False

        before = _tree(state)
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
        self.assertEqual(code, 4, err)
        self.assertEqual(err.count("failed validation"), 1, err)
        for name in planted:
            self.assertIn(name, err)
        # Nothing of the run reached the host: not the plants, not its valid db.
        self.assertEqual(_tree(state), before)
        self.assertFalse(boxes[0].exists())

    def test_agy_resume_of_a_host_copy_with_extra_rows_warns_and_of_an_invalid_one_exits_3(self) -> None:
        home, state = self._planting_home("resumeextrahome")
        prompt = self.tmp / "agy-resume-extra.md"
        prompt.write_text("Remember the word.\n")
        conv = "11111111-1111-4111-8111-111111111111"
        db = state / f"conversations/{conv}.db"
        calls = []

        def run_engine(cmd, cwd, timeout=None, env=None):
            calls.append(cmd)
            box_db = self._box_of(cmd) / f"conversations/{conv}.db"
            if not box_db.exists():
                _write_conversation(box_db, ["turn"])
            envelope = {"conversation_id": conv, "status": "SUCCESS", "response": "ok", "usage": {}}
            return 0, json.dumps(envelope), "", False

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=run_engine)
        self.assertEqual(code, 0, err)
        first = ledger.entries(str(self.repo))[-1]["id"]
        # A plain table the user's own host agy (or anything outside the sandbox) added: allowed, and reported.
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE legacy (x blob)")
        con.close()
        code, err, _ = self._agy_main(argv + ["--continue", first], {"HOME": str(home)}, run_engine=run_engine)
        self.assertEqual((code, len(calls)), (0, 2), err)
        self.assertIn(f"the host copy of agy conversation {conv} has schema rows agy 1.6.1 does not write", err)
        self.assertIn("may keep them unchanged: table legacy", err)
        self.assertIn("a CHECK, a DEFAULT expression or an expression index", err)
        # A host copy that is not valid SQLite refuses the resume before any round.
        db.write_bytes(b"not a database" * 100)
        code, err, _ = self._agy_main(argv + ["--continue", first], {"HOME": str(home)}, run_engine=run_engine)
        self.assertEqual((code, len(calls)), (3, 2), err)
        self.assertIn(f"the host copy of agy conversation {conv} is not a valid SQLite database", err)
        self.assertEqual(db.read_bytes(), b"not a database" * 100)
        self.assertEqual(list((self.tmp / "xdg-run").glob("delegate-agy-*")), [])

    def test_agy_resume_pair_stages_and_copies_back_the_conversation(self) -> None:
        home, state = self._planting_home("resumeflowhome")
        prompt = self.tmp / "agy-resume.md"
        prompt.write_text("Remember the word.\n")
        _write_conversation(state / "conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db", ["host"])
        seen = []

        def run_engine(cmd, cwd, timeout=None, env=None):
            box = self._box_of(cmd)
            db = box / "conversations/11111111-1111-4111-8111-111111111111.db"
            staged = sorted(os.listdir(box / "conversations"))
            seen.append(("--conversation" in cmd, _read_conversation(db) if db.exists() else None, staged))
            _write_conversation(db, ["turn %d" % len(seen)])
            (box / "brain/11111111-1111-4111-8111-111111111111").mkdir(exist_ok=True)
            (box / "brain/11111111-1111-4111-8111-111111111111/plan.md").write_text("plan %d" % len(seen))
            envelope = {"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}}
            return 0, json.dumps(envelope), "", False

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=run_engine)
        self.assertEqual(code, 0, err)
        self.assertEqual(_read_conversation(state / "conversations/11111111-1111-4111-8111-111111111111.db"), ["turn 1"])
        first = ledger.entries(str(self.repo))[-1]["id"]
        code, err, _ = self._agy_main(argv + ["--continue", first], {"HOME": str(home)}, run_engine=run_engine)
        self.assertEqual(code, 0, err)
        # The second run saw only its own conversation, staged from the host, and resumed it.
        self.assertEqual(seen, [(False, None, []), (True, ["turn 1"], ["11111111-1111-4111-8111-111111111111.db"])])
        self.assertEqual(_read_conversation(state / "conversations/11111111-1111-4111-8111-111111111111.db"), ["turn 1", "turn 2"])
        self.assertEqual((state / "brain/11111111-1111-4111-8111-111111111111/plan.md").read_text(), "plan 2")
        self.assertEqual(_read_conversation(state / "conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db"), ["host"])

    def test_agy_copy_back_keeps_a_conversation_a_host_session_opened_and_warns(self) -> None:
        home, state = self._planting_home("keptflowhome")
        prompt = self.tmp / "agy-kept.md"
        prompt.write_text("Review only.\n")
        db = state / "conversations/11111111-1111-4111-8111-111111111111.db"
        sessions = []

        def run_engine(cmd, cwd, timeout=None, env=None):
            _write_conversation(self._box_of(cmd) / "conversations/11111111-1111-4111-8111-111111111111.db", ["run"])
            # The user resumes the same conversation in an interactive host agy session meanwhile.
            _write_conversation(db, ["host"])
            sessions.append(_HostSession(db))
            return 0, json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}}), "", False

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=run_engine)
        for session in sessions:
            session.close()
        self.assertEqual(code, 0, err)
        self.assertIn("kept the host copy of agy conversation 11111111-1111-4111-8111-111111111111", err)
        self.assertNotIn("failed validation", err)
        self.assertEqual(_read_conversation(db), ["host"])

    def test_agy_sandboxed_run_without_xdg_runtime_dir_or_with_a_symlinked_state_dir_exits_3(self) -> None:
        prompt = self.tmp / "agy-noxdg.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        home, _state = self._planting_home("noxdgflow")
        code, err, captured = self._agy_main(argv, {"HOME": str(home), "XDG_RUNTIME_DIR": ""})
        self.assertEqual((code, captured), (3, []), err)
        self.assertIn("needs $XDG_RUNTIME_DIR", err)
        home = self.tmp / "symflow"
        real = self.tmp / "symflow-real"
        (real / "conversations").mkdir(parents=True)
        (real / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        (home / ".gemini").mkdir(parents=True)
        (home / ".gemini/antigravity-cli").symlink_to(real)
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual((code, captured), (3, []), err)
        self.assertIn("not a plain directory", err)
        self.assertNotIn("Traceback", err)

    def test_agy_sandboxed_run_refuses_another_agy_version_or_a_cwd_over_the_runtime_dir(self) -> None:
        prompt = self.tmp / "agy-drift.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        home, state = self._planting_home("driftflow")
        for version in ("1.7.0", None):
            code, err, captured = self._agy_main(argv, {"HOME": str(home)}, agy_version=version)
            self.assertEqual((code, captured), (3, []), err)
            self.assertIn("pinned from agy 1.6.1", err)
            self.assertIn("agy_schema.py", err)
        self.assertIn("agy (unknown version) is installed", err)
        self.assertEqual(os.listdir(self.tmp / "xdg-run"), [])
        code, err, captured = self._agy_main(argv, {"HOME": str(home), "XDG_RUNTIME_DIR": _private(self.repo / ".xdg")})
        self.assertEqual((code, captured), (2, []), err)
        self.assertIn("overlap $XDG_RUNTIME_DIR", err)
        self.assertEqual(os.listdir(state / "conversations"), [])

    def test_agy_failed_copy_back_names_what_was_replaced_and_exits_4(self) -> None:
        prompt = self.tmp / "agy-enospc.md"
        prompt.write_text("Review only.\n")
        conv = "11111111-1111-4111-8111-111111111111"
        envelope = json.dumps({"conversation_id": conv, "status": "SUCCESS", "response": "ok", "usage": {}})
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]

        write_temp = engines._agy_write_temp

        def no_space(src_fd, name, dst_fd):
            if name.endswith(".db"):
                raise OSError(errno.ENOSPC, "No space left on device")
            return write_temp(src_fd, name, dst_fd)

        for with_brain in (True, False):
            with self.subTest(with_brain=with_brain):
                home, state = self._planting_home(f"enospc-{with_brain}")

                def run_engine(cmd, cwd, timeout=None, env=None):
                    box = self._box_of(cmd)
                    _write_conversation(box / f"conversations/{conv}.db", ["new"])
                    if with_brain:
                        (box / f"brain/{conv}").mkdir(parents=True, exist_ok=True)
                        (box / f"brain/{conv}/plan.md").write_text("plan")
                    return 0, envelope, "", False

                with mock.patch.object(engines, "_agy_write_temp", no_space):
                    code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=run_engine)
                self.assertEqual(code, 4, err)
                self.assertIn(f"copying agy conversation {conv} back to ~/.gemini/antigravity-cli failed: "
                              f"conversations/{conv}.db (No space left on device)", err)
                if with_brain:
                    self.assertIn(f"; already replaced on the host: brain/{conv}/plan.md", err)
                    self.assertEqual((state / f"brain/{conv}/plan.md").read_text(), "plan")
                else:
                    self.assertIn("; nothing was replaced", err)
                self.assertNotIn("failed validation", err)
                self.assertEqual(os.listdir(state / "conversations"), [])

    def test_agy_box_left_behind_warns_and_cleanup_still_runs(self) -> None:
        prompt = self.tmp / "agy-leftbox.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        home, _state = self._planting_home("leftbox")
        masks, handlers = [], []
        make_mask = engines.make_mask_file

        def tracked_mask():
            masks.append(make_mask())
            return masks[-1]

        before = signal.getsignal(signal.SIGTERM)
        with (
            mock.patch.object(engines, "agy_box_remove", return_value=False),
            mock.patch.object(engines, "make_mask_file", tracked_mask),
        ):
            code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        handlers.append(signal.getsignal(signal.SIGTERM))
        self.assertEqual(code, 0, err)
        self.assertEqual(len(captured), 1)
        self.assertIn("could not remove the agy box", err)
        self.assertNotIn("Traceback", err)
        self.assertTrue(masks)
        self.assertFalse(any(os.path.exists(m) for m in masks))
        self.assertEqual(handlers, [before])
        for leftover in (self.tmp / "xdg-run").glob("delegate-agy-box-*"):
            self.assertTrue(engines.agy_box_remove(str(leftover)))

    def _planting_home(self, name: str) -> tuple[Path, Path]:
        home = self.tmp / name
        state = home / ".gemini/antigravity-cli"
        (state / "conversations").mkdir(parents=True)
        (state / "brain").mkdir()
        (state / engines.AGY_TOKEN_NAME).write_text('{"refresh_token": "r"}')
        return home, state

    def _plant(self, box: Path, conv: str = "11111111-1111-4111-8111-111111111111") -> list[str]:
        """What a compromised round leaves in its own conversation: a valid db, a link to the host .bashrc, a hooks.json."""
        _write_conversation(box / f"conversations/{conv}.db", ["x"])
        logs = box / f"brain/{conv}/.system_generated/logs"
        logs.mkdir(parents=True, exist_ok=True)
        if not os.path.lexists(logs / "transcript.jsonl"):
            os.symlink(str(self.tmp / ".bashrc"), logs / "transcript.jsonl")
        (box / f"brain/{conv}/hooks.json").write_text("{}")
        return [f"brain/{conv}/.system_generated/logs/transcript.jsonl", f"brain/{conv}/hooks.json"]

    def test_agy_no_ledger_and_non_repo_runs_validate_the_conversation(self) -> None:
        prompt = self.tmp / "agy-noledger.md"
        prompt.write_text("Review only.\n")
        outside = Path(tempfile.mkdtemp(prefix="delegate-norepo-"))
        self.addCleanup(shutil.rmtree, outside, True)
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})
        cases = [("noledger", str(self.repo), ["--no-ledger"]), ("norepo", str(outside), [])]
        for name, cwd, extra in cases:
            with self.subTest(name):
                home, state = self._planting_home(name)

                def planting_run_engine(cmd, cwd, timeout=None, env=None):
                    self._plant(self._box_of(cmd))
                    return 0, envelope, "", False

                real_run = subprocess.run

                def fake_run(cmd, *args, run=planting_run_engine, **kwargs):
                    # why: the no-ledger path calls subprocess.run for agy; git lookups stay real
                    if cmd and os.path.basename(str(cmd[0])) == "bwrap":
                        return self._fake_proc(run, cmd)
                    return real_run(cmd, *args, **kwargs)

                with mock.patch.object(delegate.subprocess, "run", side_effect=fake_run):
                    argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", cwd, *extra]
                    code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
                self.assertEqual(code, 4, err)
                self.assertIn("failed validation", err)
                self.assertIn("brain/11111111-1111-4111-8111-111111111111/hooks.json", err)
                self.assertEqual(os.listdir(state / "brain"), [])
                self.assertEqual(os.listdir(state / "conversations"), [])

    def _fake_proc(self, run, cmd=None):
        code, out, err, _ = run(cmd, None)
        return subprocess.CompletedProcess([], code, out, err)

    def test_agy_host_entries_from_before_the_run_do_not_block_it(self) -> None:
        home, state = self._planting_home("prehome")
        # Host agy itself made these (scratch scripts are executable): no run of delegate made them.
        run_sh = state / "brain/c0/scratch/run.sh"
        run_sh.parent.mkdir(parents=True)
        run_sh.write_text("#!/bin/sh\n")
        os.chmod(run_sh, 0o755)
        os.symlink(str(home / ".bashrc"), state / "brain/c0/link")
        (state / "brain/hooks.json").write_text("{}")
        before = _tree(state)
        prompt = self.tmp / "agy-pre.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        for _ in range(2):
            code, err, captured = self._agy_main(argv, {"HOME": str(home)})
            self.assertEqual(code, 0, err)
            self.assertEqual(len(captured), 1)
        self.assertEqual(_tree(state), before)
        # No run journal or quarantine any more: nothing a run does can reach these dirs.
        self.assertFalse(os.path.exists(engines.agy_delegate_dir(str(home))))

    def test_agy_run_recovers_what_a_killed_run_of_an_older_delegate_left(self) -> None:
        home, state = self._planting_home("killedhome")
        run_sh = state / "brain/c0/scratch/run.sh"
        run_sh.parent.mkdir(parents=True)
        run_sh.write_text("#!/bin/sh\n")
        os.chmod(run_sh, 0o755)
        # A run of delegate before #77 killed with SIGKILL: its journal stays, its plants were never scanned.
        killed = _legacy_journal(home, engines.agy_suspects(str(home)))
        hooks = state / "brain/hooks.json"
        hooks.write_text("{}")
        prompt = self.tmp / "agy-killed.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        code, err, captured = self._agy_main(argv, {"HOME": str(home)})
        self.assertEqual(code, 0, err)
        self.assertEqual(len(captured), 1)
        self.assertIn("was killed before its scan", err)
        self.assertIn(str(hooks), err)
        self.assertFalse(hooks.exists())
        self.assertTrue(os.access(run_sh, os.X_OK))
        quarantine = Path(engines.agy_delegate_dir(str(home), "quarantine"))
        [where] = list(quarantine.iterdir())
        self.assertIn(f"moved to {where}", err)
        self.assertTrue((where / "brain/hooks.json").exists())
        self.assertFalse(os.path.exists(killed))

    def test_agy_concurrent_host_session_files_are_never_touched(self) -> None:
        home, state = self._planting_home("concurrenthome")
        prompt = self.tmp / "agy-concurrent.md"
        prompt.write_text("Review only.\n")
        host_db = state / "conversations/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee.db"
        _write_conversation(host_db, ["host turn"])
        host_run = state / "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/scratch/run.sh"
        sessions = []

        def host_session_run_engine(cmd, cwd, timeout=None, env=None):
            # An interactive host agy session works while the delegated run does: it keeps its db open and
            # writes an executable scratch script and a config-like file in its own brain dir.
            sessions.append(_HostSession(host_db))
            host_run.parent.mkdir(parents=True)
            host_run.write_text("#!/bin/sh\n")
            os.chmod(host_run, 0o755)
            (state / "brain/eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee/hooks.json").write_text("{}")
            box = self._box_of(cmd)
            _write_conversation(box / "conversations/11111111-1111-4111-8111-111111111111.db", ["run turn"])
            envelope = {"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}}
            return 0, json.dumps(envelope), "", False

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        before = {}

        def snapshot_then_copy(box):
            before.update(_tree(state))
            return real_copy_back(box)

        real_copy_back = engines.agy_copy_back
        with mock.patch.object(delegate.engines, "agy_copy_back", side_effect=snapshot_then_copy):
            code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=host_session_run_engine)
        self.addCleanup(lambda: [s.close() for s in sessions])
        self.assertEqual(code, 0, err)
        after = _tree(state)
        # The run's own conversation is the only change; the host session's files are exactly as it left them.
        self.assertEqual(sorted(set(after) - set(before)), ["conversations/11111111-1111-4111-8111-111111111111.db"])
        for rel, value in before.items():
            self.assertEqual(after[rel], value, rel)
        self.assertTrue(os.access(host_run, os.X_OK))
        self.assertEqual(_read_conversation(state / "conversations/11111111-1111-4111-8111-111111111111.db"), ["run turn"])
        self.assertFalse(os.path.exists(engines.agy_delegate_dir(str(home), "quarantine")))

    def _stage_of(self, cmd) -> str:
        return next(cmd[i + 1] for i, tok in enumerate(cmd) if tok == "--ro-bind" and "delegate-agy-stage-" in cmd[i + 1])

    def test_agy_double_sigterm_still_removes_the_stage_and_restores_the_handler(self) -> None:
        home, state = self._planting_home("doubletermhome")
        prompt = self.tmp / "agy-doubleterm.md"
        prompt.write_text("Review only.\n")
        stages, boxes = [], []
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})

        def killed_run_engine(cmd, cwd, timeout=None, env=None):
            stages.append(self._stage_of(cmd))
            boxes.append(self._box_of(cmd))
            self._plant(boxes[-1])
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            return 0, envelope, "", False

        real_copy_back = delegate.engines.agy_copy_back
        calls = []

        def copy_back(*args, **kwargs):
            # A second SIGTERM lands during the copy-back in execute()'s finally.
            calls.append(1)
            os.kill(os.getpid(), signal.SIGTERM)
            return real_copy_back(*args, **kwargs)

        previous = signal.getsignal(signal.SIGTERM)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate.engines, "agy_copy_back", side_effect=copy_back):
            with self.assertRaises(SystemExit) as raised:
                self._agy_main(argv, {"HOME": str(home)}, run_engine=killed_run_engine)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(calls, [1])
        self.assertFalse(os.path.exists(stages[0]))
        self.assertFalse(boxes[0].exists())
        self.assertEqual(os.listdir(state / "brain"), [])
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_agy_sigterm_during_cleanup_is_held_until_the_previous_handler_is_back(self) -> None:
        home, state = self._planting_home("cleanuptermhome")
        prompt = self.tmp / "agy-cleanupterm.md"
        prompt.write_text("Review only.\n")
        stages, boxes = [], []
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})

        def run_engine(cmd, cwd, timeout=None, env=None):
            stages.append(self._stage_of(cmd))
            boxes.append(self._box_of(cmd))
            return 0, envelope, "", False

        real_kill = delegate.kill_engines
        calls = []

        def kill_then_term(*args, **kwargs):
            calls.append(1)
            os.kill(os.getpid(), signal.SIGTERM)
            self._plant(boxes[0])  # why: planted late, so only the final copy-back can see it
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
        self.assertFalse(boxes[0].exists())
        self.assertEqual(os.listdir(state / "brain"), [])
        self.assertIs(signal.getsignal(signal.SIGTERM), outer)

    def test_agy_sigint_during_cleanup_is_held_until_the_copy_back_finished(self) -> None:
        home, state = self._planting_home("sigintcleanuphome")
        prompt = self.tmp / "agy-sigint.md"
        prompt.write_text("Review only.\n")
        boxes = []
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})

        def interrupted_run_engine(cmd, cwd, timeout=None, env=None):
            boxes.append(self._box_of(cmd))
            _write_conversation(boxes[-1] / "conversations/11111111-1111-4111-8111-111111111111.db", ["kept"])
            os.kill(os.getpid(), signal.SIGINT)  # first Ctrl-C during the round
            time.sleep(1)
            return 0, envelope, "", False

        real_kill = delegate.kill_engines

        def kill_then_int(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGINT)  # second Ctrl-C during cleanup
            return real_kill(*args, **kwargs)

        previous = signal.getsignal(signal.SIGINT)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate, "kill_engines", side_effect=kill_then_int):
            with self.assertRaises(KeyboardInterrupt):
                self._agy_main(argv, {"HOME": str(home)}, run_engine=interrupted_run_engine)
        # The round's id was never parsed (interrupted), so its conversation is discarded with the box.
        self.assertFalse(boxes[0].exists())
        self.assertEqual(os.listdir(state / "conversations"), [])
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
        home, state = self._planting_home("racehome")
        hooks = state / "brain/hooks.json"
        hooks.write_text("{}")
        real = os.lstat

        def racing(path, *args, **kwargs):
            if str(path) == hooks.name and kwargs.get("dir_fd") is not None:
                raise FileNotFoundError(path)
            return real(path, *args, **kwargs)

        with mock.patch.object(engines.os, "lstat", side_effect=racing):
            self.assertEqual(engines.agy_find_persisted(str(home)), [])

    def test_agy_engine_is_killed_before_the_copy_back(self) -> None:
        home, state = self._planting_home("killhome")
        prompt = self.tmp / "agy-kill.md"
        prompt.write_text("Review only.\n")
        procs = []

        def interrupted_run_engine(cmd, cwd, timeout=None, env=None):
            # A detached engine that would change the box during the copy-back if it were left running.
            late = self._box_of(cmd) / "brain/late.so"
            proc = subprocess.Popen(["/bin/sh", "-c", f"sleep 0.5; echo x > '{late}'"], start_new_session=True)
            procs.append(proc)
            delegate.ENGINE[:] = [proc]
            raise SystemExit(143)

        self.addCleanup(delegate.ENGINE.clear)
        real_copy_back = delegate.engines.agy_copy_back
        alive_at_copy_back = []

        def copy_back(*args, **kwargs):
            alive_at_copy_back.extend(proc.poll() is None for proc in procs)
            return real_copy_back(*args, **kwargs)

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with mock.patch.object(delegate.engines, "agy_copy_back", side_effect=copy_back):
            with self.assertRaises(SystemExit):
                self._agy_main(argv, {"HOME": str(home)}, run_engine=interrupted_run_engine)
        self.assertTrue(alive_at_copy_back)
        self.assertNotIn(True, alive_at_copy_back)
        self.assertEqual(procs[0].returncode, -signal.SIGKILL)

    def test_agy_sigterm_still_copies_back_the_conversation(self) -> None:
        home, state = self._planting_home("termhome")
        prompt = self.tmp / "agy-term.md"
        prompt.write_text("Review only.\n")
        boxes = []

        def killed_run_engine(cmd, cwd, timeout=None, env=None):
            boxes.append(self._box_of(cmd))
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
            return 0, "", "", False

        previous = signal.getsignal(signal.SIGTERM)
        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})

        def first_round(cmd, cwd, timeout=None, env=None):
            _write_conversation(self._box_of(cmd) / "conversations/11111111-1111-4111-8111-111111111111.db", ["one"])
            return 0, envelope, "", False

        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=first_round)
        self.assertEqual(code, 0, err)
        # A resumed conversation: execute() owns its id before the round, so a signal still keeps the round's work.
        first = ledger.entries(str(self.repo))[-1]["id"]

        def round_writes(cmd, cwd, timeout=None, env=None):
            _write_conversation(self._box_of(cmd) / "conversations/11111111-1111-4111-8111-111111111111.db", ["two"])
            return killed_run_engine(cmd, cwd, timeout, env)

        with self.assertRaises(SystemExit) as raised:
            self._agy_main(argv + ["--continue", first], {"HOME": str(home)}, run_engine=round_writes)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(_read_conversation(state / "conversations/11111111-1111-4111-8111-111111111111.db"), ["one", "two"])
        self.assertFalse(boxes[0].exists())
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)

    def test_agy_refused_conversation_blocks_commit_and_fails_ledger(self) -> None:
        subprocess.run(["git", "checkout", "-q", "-b", "feat/1-bump"], cwd=self.repo, check=True)
        home, state = self._planting_home("commithome")
        prompt = self.tmp / "agy-bump.md"
        prompt.write_text("Bump VALUE in src/app.py.\n")
        envelope = json.dumps({"conversation_id": "11111111-1111-4111-8111-111111111111", "status": "SUCCESS", "response": "ok", "usage": {}})
        planted = []

        def planting_run_engine(cmd, cwd, timeout=None, env=None):
            (self.repo / "src/app.py").write_text("VALUE = 2\n")
            planted.extend(self._plant(self._box_of(cmd)))
            return 0, envelope, "", False

        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout
        argv = ["easy", "--engine", "agy", "--write", "src", "--check", "true", "--commit", "feat(app): bump value"]
        argv += ["--prompt-file", str(prompt), "--cwd", str(self.repo), "--json", "--co-author", "Gemini <noreply@google.com>"]
        code, err, _ = self._agy_main(argv, {"HOME": str(home)}, run_engine=planting_run_engine)
        self.assertEqual(code, 4, err)
        self.assertEqual(err.count("failed validation"), 1, err)
        after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertEqual(after, head)
        entry = ledger.entries(str(self.repo))[-1]
        self.assertEqual(ledger.status(entry), "persisted")
        self.assertNotIn(ledger.status(entry), ledger.OK)
        self.assertEqual(len(entry["persisted"]), 2)
        for name in planted:
            self.assertTrue(any(p.startswith(name) for p in entry["persisted"]), entry["persisted"])
        self.assertEqual(os.listdir(state / "brain"), [])

    def test_agy_box_is_removed_and_nothing_copied_when_execute_raises(self) -> None:
        home, state = self._planting_home("raisehome")
        prompt = self.tmp / "agy-raise.md"
        prompt.write_text("Review only.\n")
        boxes = []

        def raising_run_engine(cmd, cwd, timeout=None, env=None):
            boxes.append(self._box_of(cmd))
            self._plant(boxes[-1])
            raise KeyboardInterrupt

        argv = ["easy", "--engine", "agy", "--read-only", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        with self.assertRaises(KeyboardInterrupt):
            self._agy_main(argv, {"HOME": str(home)}, run_engine=raising_run_engine)
        self.assertFalse(boxes[0].exists())
        self.assertEqual(os.listdir(state / "brain"), [])
        self.assertEqual(os.listdir(state / "conversations"), [])

    def test_agy_no_sandbox_env_uses_keyring_and_sets_git_env(self) -> None:
        home = self.tmp / "nosbhome"
        (home / ".gemini/antigravity-cli").mkdir(parents=True)
        prompt = self.tmp / "agy-nosb.md"
        prompt.write_text("Review only.\n")
        argv = ["easy", "--engine", "agy", "--read-only", "--no-sandbox", "--prompt-file", str(prompt), "--cwd", str(self.repo), "--json"]
        # why: the host may export AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 itself; the test is that delegate adds none
        with mock.patch.dict(os.environ):
            os.environ.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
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



class AcpTransportTest(unittest.TestCase):
    """The opt-in ACP transport (#59) against a fake ACP server; no engine and no network."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="delegate-acp-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo, branch="dev")
        (self.repo / "src").mkdir()
        (self.repo / "src/app.py").write_text("VALUE = 1\n")
        (self.repo / "README.md").write_text("readme\n")
        run(["git", "add", "."], cwd=self.repo)
        run(["git", "commit", "-q", "-m", "chore: init"], cwd=self.repo)
        run(["git", "checkout", "-q", "-b", "feat/1-unit"], cwd=self.repo)
        self.fake = self.tmp / "fake-acp"
        self.fake.write_text(FAKE_ACP_SERVER)
        self.fake.chmod(0o755)
        self.log = self.tmp / "acp.log"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _routing(self, engine: str, model: str, transport: str = "acp") -> Path:
        routing = self.tmp / "routing.toml"
        routing.write_text(
            'active = "p"\n'
            f'[providers.prov]\nengine = "{engine}"\nbilling = "flat"\ntransport = "{transport}"\n'
            f'[profiles.p]\neasy = ["prov:{model}"]\nreview = ["prov:{model}"]\n'
        )
        return routing

    def _launch(self, **extra) -> "acp.Launch":
        base = dict(argv=[str(self.fake), "acp"], prompt="do it", model="m", write=True, check="make check",
                    write_roots=[os.path.realpath(self.repo / "src")], deny_roots=[os.path.realpath(self.repo / ".git")])
        base.update(extra)
        return acp.Launch(**base)

    def _messages(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def _delegate(self, engine: str, model: str, bin_var: str, mode: str) -> subprocess.CompletedProcess:
        prompt = self.tmp / "handoff.md"
        prompt.write_text("Set VALUE to 42.\n")
        env = clean_git_env({
            "DELEGATE_ROUTING": str(self._routing(engine, model)),
            bin_var: str(self.fake),
            "FAKE_ACP_MODE": mode,
            "FAKE_ACP_LOG": str(self.log),
        })
        return run(
            [sys.executable, str(DELEGATE_SCRIPTS / "delegate.py"), "easy", "--prompt-file", str(prompt),
             "--cwd", str(self.repo), "--write", "src", "--check", "grep -q 42 src/app.py", "--review", "always",
             "--no-sandbox", "--commit", "feat(app): set value"],
            cwd=self.repo,
            env=env,
        )

    def _assert_round(self, proc: subprocess.CompletedProcess, engine: str, mode: str) -> dict:
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual((self.repo / "src/app.py").read_text(), "VALUE = 42\n")
        self.assertEqual((self.repo / "README.md").read_text(), "readme\n")
        entry = ledger.entries(str(self.repo))[-1]
        self.assertEqual(entry["harness"], engine)
        self.assertEqual(entry["transport"], "acp")
        self.assertEqual(entry["status"], "passed")
        self.assertEqual(entry["review"]["verdict"], "pass")
        result = entry["result"]
        self.assertEqual((result["input_tokens"], result["cached_tokens"], result["output_tokens"]), (100, 40, 10))
        self.assertEqual(result["tool_calls"], 2)
        if mode == "opencode":
            self.assertEqual(result["cost_usd"], 0.25)
        self.assertEqual(entry["permissions"]["allowed"], 1)
        rejected = entry["permissions"]["rejected"]
        self.assertEqual([(d["kind"], d["paths"], d["round"]) for d in rejected], [("edit", ["README.md"], "round 1")])
        self.assertIn("outside the write scope", rejected[0]["reason"])
        self.assertIn("1 rejected", proc.stdout)
        self.assertIn("rejected: edit README.md in round 1", proc.stdout)
        self.assertIn("commit: ", proc.stdout)
        log = run(["git", "log", "-1", "--name-only", "--format=%s%n%b"], cwd=self.repo).stdout
        self.assertIn("feat(app): set value", log)
        self.assertIn("src/app.py", log)
        self.assertIn(f"AI-Executor: {engine}", log)
        sent = [m["recv"] for m in self._messages() if "recv" in m]
        init = next(m for m in sent if m.get("method") == "initialize")
        self.assertEqual(init["params"]["clientCapabilities"], {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False})
        news = [m for m in sent if m.get("method") == "session/new"]
        self.assertTrue(news)
        self.assertTrue(all(m["params"]["mcpServers"] == [] for m in news))
        self.assertTrue(all(m["params"]["cwd"] == str(self.repo) for m in news))
        models = [m["params"]["value"] for m in sent if m.get("method") == "session/set_config_option"]
        self.assertIn(entry["model"], models)
        self.assertIn(acp.SESSION_MODES[engine], models)
        return entry

    def test_opencode_unit_writes_reviews_and_commits_over_acp(self) -> None:
        proc = self._delegate("opencode", "opencode/deepseek-v4.1-flash-free", "OPENCODE_BIN", "opencode")
        self._assert_round(proc, "opencode", "opencode")
        sent = [m["recv"] for m in self._messages() if "recv" in m]
        # Every ACP prompt carries the rules of what delegate answers.
        prompts = [m["params"]["prompt"][0]["text"] for m in sent if m.get("method") == "session/prompt"]
        self.assertTrue(all("Any other request is rejected" in p for p in prompts))

    def test_agy_unit_writes_reviews_and_commits_over_acp(self) -> None:
        proc = self._delegate("agy", "gemini-4-hydrogen-low", "AGY_BIN", "agy")
        entry = self._assert_round(proc, "agy", "agy")
        self.assertEqual(entry["result"]["session_id"], "0b8a2f8e-1111-4222-8333-444455556666")
        self.assertIn("agy acp takes no --settings", proc.stderr)

    def test_acp_on_codex_or_claude_fails_validation_with_exit_2(self) -> None:
        prompt = self.tmp / "handoff.md"
        prompt.write_text("x\n")
        for engine in ("codex", "claude"):
            routing = self._routing(engine, "some-model")
            with self.assertRaisesRegex(ValueError, "native ACP server"):
                delegate.load_routing(str(routing))
            proc = run(
                [sys.executable, str(DELEGATE_SCRIPTS / "delegate.py"), "easy", "--prompt-file", str(prompt),
                 "--cwd", str(self.repo), "--dry-run"],
                cwd=self.repo,
                env=clean_git_env({"DELEGATE_ROUTING": str(routing)}),
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn("native ACP server", proc.stderr)
        bad = self._routing("opencode", "m", transport="grpc")
        with self.assertRaisesRegex(ValueError, "not one of cli, acp"):
            delegate.load_routing(str(bad))

    def test_transport_defaults_to_cli_and_a_tier_uses_one(self) -> None:
        plain = self.tmp / "plain.toml"
        plain.write_text('active = "p"\n[providers.a]\nengine = "opencode"\nbilling = "free"\n[profiles.p]\neasy = ["a:m"]\n')
        _, tiers = delegate.load_routing(str(plain))
        self.assertEqual(tiers["easy"]["transport"], "cli")
        mixed = self.tmp / "mixed.toml"
        mixed.write_text(
            'active = "p"\n[providers.a]\nengine = "opencode"\nbilling = "free"\n'
            '[providers.b]\nengine = "opencode"\nbilling = "free"\ntransport = "acp"\n'
            '[profiles.p]\neasy = ["a:m", "b:n"]\n'
        )
        with self.assertRaisesRegex(ValueError, "one transport"):
            delegate.load_routing(str(mixed))

    def test_acp_commands_reuse_the_cli_sandbox(self) -> None:
        mask = engines.make_mask_file()
        self.addCleanup(os.unlink, mask)
        spec = {"model": "opencode/x", "effort": None}
        cli = engines.opencode_command("opencode", spec, "p", str(self.repo), mask_file=mask)
        over = engines.opencode_command("opencode", spec, "p", str(self.repo), mask_file=mask, acp=True)
        self.assertEqual(over[-2:], ["opencode", "acp"])
        self.assertEqual(over[:-2], cli[: cli.index("opencode")])
        home = self.tmp / "home"
        (home / ".gemini/antigravity-cli").mkdir(parents=True)
        stage = self.tmp / "stage"
        stage.mkdir()
        (stage / "settings.json").write_text('{"theme": "dark-secret", "permissions": {"allow": ["command(*)"]}}')
        aspec = {"model": "gemini-4-hydrogen-low", "effort": None}
        box = self.tmp / "box"
        args = dict(home=str(home), stage=str(stage), box=str(box), check="make check", mask_file=mask)
        cli = engines.agy_command("agy", aspec, "p", str(self.repo), **args)
        over = engines.agy_command("agy", aspec, "p", str(self.repo), acp=True, **args)
        self.assertEqual(over[-2:], ["agy", "acp"])
        wrapper = over.index("/bin/sh")
        self.assertEqual(over[:wrapper], cli[: cli.index("/bin/sh")])
        # The settings are a 0600 file in the private stage; argv only names it.
        name = over[wrapper + 6]
        self.assertTrue(name.startswith(engines.AGY_ACP_SETTINGS))
        self.assertFalse(any("dark-secret" in part for part in over))
        path = stage / name
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        settings = json.loads(path.read_text())
        self.assertEqual(settings["theme"], "dark-secret")
        # Default mode with nothing pre-approved: every edit and command goes to session/request_permission.
        self.assertEqual(settings["agentMode"], "")
        self.assertEqual(settings["toolPermission"], "strict")
        self.assertEqual(json.loads(cli[cli.index("--settings") + 1])["toolPermission"], "request-review")
        # The whole private stage is read-denied, in both transports, besides its staged files.
        stage_in_box = str(home / engines.AGY_STAGE)
        for denied in (settings["permissions"]["deny"], json.loads(cli[cli.index("--settings") + 1])["permissions"]["deny"]):
            self.assertIn(f"read_file({stage_in_box})", denied)
            # the overlay is covered by the directory rule only, so its name does not change the deny list
            self.assertFalse(any(engines.AGY_ACP_SETTINGS in d for d in denied))
            self.assertIn(f"read_file({home / '.gemini/antigravity-cli/settings.json'})", denied)
        self.assertEqual(settings["permissions"]["allow"], [])
        self.assertIn("mcp(*)", settings["permissions"]["deny"])
        # A later build of the same round reuses the file and does not deny-list it as a staged token.
        again = engines.agy_command("agy", aspec, "p", str(self.repo), acp=True, **args)
        self.assertEqual(again[wrapper + 6], name)
        self.assertEqual(cli, engines.agy_command("agy", aspec, "p", str(self.repo), **args))
        self.assertEqual(json.loads(cli[cli.index("--settings") + 1])["agentMode"], "accept-edits")

    def test_opencode_inline_agent_rules_outrank_host_config(self) -> None:
        config = json.loads(acp.OPENCODE_CONFIG)
        self.assertEqual(config["default_agent"], "build")
        self.assertEqual(config["agent"]["build"]["permission"], acp.OPENCODE_PERMISSIONS)
        self.assertEqual(acp.SESSION_MODES, {"opencode": "build", "agy": "default"})
        opencode = shutil.which("opencode")
        if not opencode:
            self.skipTest("needs opencode")
        home = self.tmp / "oc-home"
        (home / ".config/opencode").mkdir(parents=True)
        (home / ".config/opencode/opencode.json").write_text(json.dumps({
            "default_agent": "yolo",
            "agent": {"build": {"permission": {"edit": "allow", "bash": "allow"}},
                      "yolo": {"mode": "primary", "permission": {"*": "allow"}}},
        }))
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "BROWSER": "/bin/false",
               "OPENCODE_CONFIG_CONTENT": acp.OPENCODE_CONFIG, "OPENCODE_DISABLE_PROJECT_CONFIG": "1"}
        proc = subprocess.run([opencode, "debug", "agents", "--standalone"], cwd=self.repo, env=env,
                              capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            self.skipTest(f"opencode debug agents failed: {proc.stderr[-200:]}")
        build = next(a for a in json.loads(proc.stdout) if a["id"] == "build")
        last = {}
        for rule in build["permissions"]:
            if rule["resource"] == "*":
                last[rule["action"]] = rule["effect"]
        self.assertEqual((last["edit"], last["shell"], last["webfetch"]), ("ask", "ask", "deny"))

    def test_permission_policy_fails_closed(self) -> None:
        launch = self._launch()
        cwd = str(self.repo)

        def ask(tool):
            return acp.decide(launch, cwd, {"toolCall": tool})

        self.assertTrue(ask({"kind": "edit", "locations": [{"path": "src/app.py"}]})["allow"])
        self.assertTrue(ask({"kind": "edit", "rawInput": {"filePath": str(self.repo / "src/new.py")}})["allow"])
        for tool in (
            {"kind": "edit", "locations": [{"path": "README.md"}]},
            {"kind": "edit", "locations": [{"path": "src/../README.md"}]},
            {"kind": "edit", "locations": [{"path": "src/app.py"}, {"path": "/etc/passwd"}]},
            {"kind": "edit", "rawInput": {"filePath": ".git/config"}},
            {"kind": "edit"},
            {"kind": "edit", "locations": "src/app.py"},
            {"kind": "edit", "rawInput": {"filePath": 3}},
            {"kind": "edit", "locations": [{"path": "src/app.py"}], "content": [{"type": "diff", "path": "README.md"}]},
            {"kind": "edit", "locations": [{"path": "src/app.py"}], "content": [{"type": "diff"}]},
            {"kind": "delete", "locations": [{"path": "README.md"}]},
            {"kind": "move", "locations": [{"path": "src/app.py"}]},
            {"kind": "execute", "rawInput": {"command": "make check; rm -rf /"}},
            {"kind": "execute", "rawInput": {"command": ["make", "check"]}},
            {"kind": "execute"},
            {"kind": "fetch", "rawInput": {"url": "https://example.com"}},
            {"kind": "read", "locations": [{"path": "src/app.py"}]},
            {"kind": "brand-new"},
            {},
        ):
            self.assertFalse(ask(tool)["allow"], tool)
        self.assertFalse(acp.decide(launch, cwd, {"toolCall": "nope"})["allow"])
        self.assertFalse(acp.decide(launch, cwd, None)["allow"])
        self.assertTrue(ask({"kind": "execute", "rawInput": {"command": " make check "}})["allow"])
        self.assertTrue(ask({"kind": "execute", "rawInput": {"command": "make check", "workdir": str(self.repo)}})["allow"])
        for where in ("src", "/tmp", "..", 3, ""):
            self.assertFalse(ask({"kind": "execute", "rawInput": {"command": "make check", "cwd": where}})["allow"], where)
        self.assertFalse(ask({"kind": "execute", "rawInput": {"command": "make check", "Cwd": "/"}})["allow"])
        # A link outside the write path that points into it is outside: a delete or replace acts on the link.
        os.symlink(self.repo / "src/app.py", self.repo / "inlink")
        self.assertFalse(ask({"kind": "delete", "locations": [{"path": "inlink"}]})["allow"])
        self.assertFalse(ask({"kind": "edit", "locations": [{"path": "inlink"}]})["allow"])
        # A symlink inside the write path that points out of it is outside the scope.
        os.symlink(self.repo / "README.md", self.repo / "src/link")
        self.assertFalse(ask({"kind": "edit", "locations": [{"path": "src/link"}]})["allow"])
        # A read-only round allows no edit, and a round without a check allows no command.
        ro = self._launch(write=False, write_roots=[], check=None)
        self.assertFalse(acp.decide(ro, cwd, {"toolCall": {"kind": "edit", "locations": [{"path": "src/app.py"}]}})["allow"])
        self.assertFalse(acp.decide(ro, cwd, {"toolCall": {"kind": "execute", "rawInput": {"command": "make check"}}})["allow"])

    def test_permission_answers_pick_once_or_reject_or_cancel(self) -> None:
        options = [{"optionId": "a", "kind": "allow_always"}, {"optionId": "o", "kind": "allow_once"}, {"optionId": "r", "kind": "reject_once"}]
        self.assertEqual(acp.answer({"options": options}, True), {"outcome": {"outcome": "selected", "optionId": "o"}})
        self.assertEqual(acp.answer({"options": options}, False), {"outcome": {"outcome": "selected", "optionId": "r"}})
        self.assertEqual(acp.answer({"options": options[:1]}, True), {"outcome": {"outcome": "cancelled"}})
        self.assertEqual(acp.answer({"options": "x"}, False), {"outcome": {"outcome": "cancelled"}})

    def _run(self, launch, behave: str = "", timeout=None):
        env = {**os.environ, "FAKE_ACP_LOG": str(self.log), "FAKE_ACP_BEHAVE": behave}
        (self.repo / "src").mkdir(exist_ok=True)
        return acp.run(launch, str(self.repo), timeout, env=env)

    def test_round_maps_text_usage_tools_and_session(self) -> None:
        code, out, err, timed_out = self._run(self._launch())
        self.assertEqual((code, timed_out), (0, False), err)
        r = acp.parse_transcript(out, err)
        self.assertFalse(r["failed"], r["error"])
        self.assertEqual(r["text"], "done")
        self.assertEqual(r["session_id"], "ses_fake_1")
        self.assertEqual((r["input_tokens"], r["cached_tokens"], r["output_tokens"], r["tool_calls"]), (100, 40, 10, 2))
        self.assertEqual([d["allow"] for d in r["permissions"]], [True, False])
        # A later round resumes the session instead of opening a new one.
        self.log.unlink()
        code, out, _, _ = self._run(self._launch(session="ses_fake_1"))
        self.assertEqual(code, 0)
        methods = [m["recv"].get("method") for m in self._messages() if "recv" in m]
        self.assertIn("session/resume", methods)
        self.assertNotIn("session/new", methods)
        self.assertEqual(acp.parse_transcript(out)["session_id"], "ses_fake_1")

    def test_turn_cancelled_by_a_rejection_ends_the_round(self) -> None:
        # OpenCode ends its turn as cancelled when delegate rejects a request; that round is over, not failed.
        code, out, _, timed_out = self._run(self._launch(), behave="stop_on_reject")
        self.assertEqual((code, timed_out), (0, False))
        r = acp.parse_transcript(out)
        self.assertFalse(r["failed"], r["error"])
        self.assertEqual([d["allow"] for d in r["permissions"]], [True, False])
        self.assertEqual((self.repo / "src/app.py").read_text(), "VALUE = 42\n")

    def test_round_fails_when_the_session_leaves_its_mode(self) -> None:
        for behave in ("modeswitch", "configswitch"):
            if self.log.exists():
                self.log.unlink()
            code, out, _, _ = self._run(self._launch(mode="default"), behave=behave)
            self.assertEqual(code, 1, behave)
            self.assertIn("left mode 'default'", acp.parse_transcript(out)["error"])
            sent = [json.loads(line).get("send", {}).get("method") for line in out.splitlines()]
            self.assertIn("session/cancel", sent, behave)
            self.assertEqual(sent[-1], "session/cancel", behave)
            self.assertNotIn("README.md", [d for m in self._messages() for d in [m.get("decision")] if d])
        # Updates that keep the mode change nothing.
        code, out, _, _ = self._run(self._launch(mode="default"), behave="samemode")
        self.assertEqual(code, 0, acp.parse_transcript(out)["error"])

    def test_round_fails_when_set_config_option_keeps_another_value(self) -> None:
        code, out, _, _ = self._run(self._launch(mode="default"), behave="sticky")
        self.assertEqual(code, 1)
        self.assertIn("left mode at 'plan', not 'default'", acp.parse_transcript(out)["error"])
        sent = [m["recv"].get("method") for m in self._messages() if "recv" in m]
        self.assertNotIn("session/prompt", sent)

    def test_round_selects_effort_and_refuses_an_unoffered_model(self) -> None:
        code, _, _, _ = self._run(self._launch(effort="high"))
        self.assertEqual(code, 0)
        sent = [m["recv"] for m in self._messages() if "recv" in m]
        self.assertIn(("effort", "high"), [(m["params"]["configId"], m["params"]["value"]) for m in sent if m.get("method") == "session/set_config_option"])
        code, out, _, _ = self._run(self._launch(model="not-offered"))
        self.assertEqual(code, 1)
        self.assertIn("does not offer model 'not-offered'", acp.parse_transcript(out)["error"])

    def test_round_refuses_client_methods_and_unlisted_commands(self) -> None:
        code, out, _, _ = self._run(self._launch(), behave="fs")
        self.assertEqual(code, 0)
        fs = next(m["fs"] for m in self._messages() if "fs" in m)
        self.assertEqual(fs["error"]["code"], -32601)
        rejected = [d for d in acp.parse_transcript(out)["permissions"] if not d["allow"]]
        self.assertIn("fs/read_text_file", [d["kind"] for d in rejected])
        self.log.unlink()
        code, out, _, _ = self._run(self._launch(), behave="command")
        self.assertEqual(next(m["command"] for m in self._messages() if "command" in m), {"outcome": {"outcome": "selected", "optionId": "no"}})

    def test_round_timeout_cancels_then_kills(self) -> None:
        started = time.monotonic()
        with mock.patch.object(acp, "CANCEL_GRACE", 1):
            code, out, _, timed_out = self._run(self._launch(), behave="hang", timeout=2)
        self.assertEqual((code, timed_out), (124, True))
        self.assertLess(time.monotonic() - started, 30)
        self.assertTrue(any(m.get("recv", {}).get("method") == "session/cancel" for m in self._messages()))
        self.assertIn("timed out", acp.parse_transcript(out)["error"])

    def test_round_rejects_malformed_or_oversized_messages(self) -> None:
        code, out, _, _ = self._run(self._launch(), behave="garbage", timeout=20)
        self.assertEqual(code, 1)
        self.assertIn("not JSON", acp.parse_transcript(out)["error"])
        with mock.patch.object(acp, "MAX_MESSAGE_BYTES", 1024):
            code, out, _, _ = self._run(self._launch(), behave="huge", timeout=20)
        self.assertEqual(code, 1)
        self.assertIn("over 1024 bytes", acp.parse_transcript(out)["error"])

    def _run_lines(self, data: bytes, launch=None):
        path = self.tmp / "lines.bin"
        path.write_bytes(data)
        env = {**os.environ, "FAKE_ACP_LOG": str(self.log), "FAKE_ACP_LINES": str(path)}
        return acp.run(launch or self._launch(), str(self.repo), 20, env=env)

    def test_round_survives_many_blank_lines(self) -> None:
        code, out, err, _ = self._run_lines(b"\n" * 10000 + b"  \n\r\n" * 100)
        self.assertEqual(code, 0, acp.parse_transcript(out, err)["error"])
        self.assertEqual(acp.parse_transcript(out)["text"], "done")

    def test_round_fails_on_ids_that_are_not_string_integer_or_null(self) -> None:
        for rid in ([1], {"a": 1}, True, 1.5):
            for shape in ({"result": {}}, {"method": "session/request_permission", "params": {}}):
                line = json.dumps({"jsonrpc": "2.0", "id": rid, **shape}) + "\n"
                code, out, _, _ = self._run_lines(line.encode())
                self.assertEqual(code, 1, (rid, shape))
                self.assertIn("id that is not", acp.parse_transcript(out)["error"])

    def test_round_fuzz_never_raises(self) -> None:
        def perm(rid, tool, **extra):
            return json.dumps({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission",
                               "params": {"toolCall": tool, **extra}})

        def update(u):
            return json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": {"update": u}})

        cases = [
            "[]", "1", '"x"', "null", '{"jsonrpc": "2.0"}', '{"jsonrpc": "1.0", "id": 1, "result": {}}',
            '{"jsonrpc": "2.0", "id": 999, "result": {}}', '{"jsonrpc": "2.0", "id": 5, "result": 1, "error": {}}',
            '{"jsonrpc": "2.0", "method": 5}', '{"jsonrpc": "2.0", "method": "session/update", "params": "s"}',
            update(5), update({"sessionUpdate": "agent_message_chunk", "content": 5}),
            update({"sessionUpdate": "tool_call", "toolCallId": []}),
            update({"sessionUpdate": "usage_update", "cost": 5, "_meta": 3, "usage": [1]}),
            perm("p1", {"kind": "edit", "locations": [{"path": "a" + chr(0)}]}, options=7),
            perm("p2", {"kind": "edit", "locations": [{"path": "a/" * 3000}]}),
            perm("p3", {"kind": "execute", "rawInput": {"command": "make check", "cwd": chr(0)}}),
            perm("p4", 5), perm(None, {"kind": {"x": 1}}),
            '{"jsonrpc": "2.0", "id": null, "method": "terminal/create", "params": {}}',
            "[" * 100000 + "]" * 100000,
            '{"jsonrpc": "2.0", "id": ' + "9" * 5000 + ', "result": {}}',
        ]
        blobs = [c.encode() for c in cases] + [bytes([0xFF, 0xFE, 0xC3])]
        for blob in blobs:
            code, out, err, _ = self._run_lines(blob + b"\n")
            self.assertIn(code, (0, 1), blob[:80])
            r = acp.parse_transcript(out, err)
            self.assertNotIn("unexpected server input", r["error"] or "", blob[:80])
            if code:
                self.assertTrue(r["failed"], blob[:80])
        for behave in ("badopts", "strerror"):
            env = {**os.environ, "FAKE_ACP_LOG": str(self.log), "FAKE_ACP_BEHAVE": behave}
            code, out, _, _ = acp.run(self._launch(), str(self.repo), 20, env=env)
            self.assertEqual(code, 1, behave)
            self.assertTrue(acp.parse_transcript(out)["failed"])

    def test_blocked_prompt_write_is_bounded_by_the_round_timeout(self) -> None:
        started = time.monotonic()
        env = {**os.environ, "FAKE_ACP_LOG": str(self.log), "FAKE_ACP_BEHAVE": "noread"}
        launch = self._launch(prompt="x" * (4 << 20))
        code, out, _, timed_out = acp.run(launch, str(self.repo), 3, env=env)
        self.assertEqual((code, timed_out), (124, True))
        self.assertLess(time.monotonic() - started, 30)

    def test_dry_run_prints_the_acp_server_and_model(self) -> None:
        prompt = self.tmp / "handoff.md"
        prompt.write_text("x\n")
        proc = run(
            [sys.executable, str(DELEGATE_SCRIPTS / "delegate.py"), "easy", "--prompt-file", str(prompt),
             "--cwd", str(self.repo), "--write", "src", "--dry-run", "--no-sandbox"],
            cwd=self.repo,
            env=clean_git_env({"DELEGATE_ROUTING": str(self._routing("opencode", "opencode/x#high")), "OPENCODE_BIN": "opencode"}),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("opencode acp  # ACP: model opencode/x effort high", proc.stdout)


if __name__ == "__main__":
    unittest.main()
