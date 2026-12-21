#!/usr/bin/env python3
"""Engine adapters for delegate.py: opencode, codex, claude and agy (Antigravity CLI).

Each adapter knows how to build a sandboxed CLI invocation, continue an engine session,
and parse JSON event output into a normalized summary dict.
"""
from __future__ import annotations

import atexit
import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scope as scoping  # noqa: E402

ENGINES = ["opencode", "codex", "claude", "agy"]
DEFAULT_ENGINE = "opencode"
ORDER = ["easy", "medium", "hard"]
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
EFFORT_ENGINES = {"codex", "claude"}
WRITE_MODES = {"auto", "acceptEdits", "dontAsk"}

ENGINE_TIERS = {
    "opencode": {
        "easy": {"model": "opencode/hy4-flash-free", "effort": None},
        "medium": {"model": "opencode/deepseek-v4.1-flash-free", "effort": None},
        "hard": {"model": "opencode/deepseek-v4.1-flash-free", "effort": None},
    },
    "codex": {
        "easy": {"model": "gpt-6.2-sol", "effort": "low"},
        "medium": {"model": "gpt-6.2-sol", "effort": "medium"},
        "hard": {"model": "gpt-6.2-sol", "effort": "high"},
    },
    "claude": {
        "easy": {"model": "claude-sonnet-5-5", "effort": "low"},
        "medium": {"model": "claude-opus-5-5", "effort": "medium"},
        "hard": {"model": "claude-opus-5-5", "effort": "xhigh"},
    },
    # why: agy model IDs carry the effort as a suffix (`agy models`), so the built-in tiers need no effort
    "agy": {
        "easy": {"model": "gemini-4-hydrogen-low", "effort": None},
        "medium": {"model": "gemini-4-carbon-medium", "effort": None},
        "hard": {"model": "gemini-4-neon-high", "effort": None},
    },
}

PROFILE = "delegate"
CODEX_CHECK_SERVER = "delegate_check"
CLAUDE_CHECK_SERVER = "delegate-check"
CLAUDE_CHECK_TOOL = f"mcp__{CLAUDE_CHECK_SERVER}__run_check"
FREE_EXTRA = {"opencode/big-pickle"}
OPENCODE_STATE_DIRS = (".local/share/opencode", ".local/state/opencode", ".cache/opencode", ".config/opencode")
AGY_STATE_DIRS = (".gemini/antigravity-cli",)


def is_free(model: str) -> bool:
    base = model.split("#", 1)[0]
    return base.endswith("-free") or base in FREE_EXTRA


def free_models(opencode: str = "opencode") -> list[str]:
    out = subprocess.run([opencode, "models"], capture_output=True, text=True).stdout
    return [m for m in out.split() if is_free(m)]


def resolve_git_dirs(cwd: str, git_dirs: tuple[str, ...] | list[str] | None = None) -> list[str]:
    """Unique existing git paths (worktree .git entry and shared git common dir) to protect."""
    raw = (scoping.git_entry(cwd), scoping.git_common_dir(cwd)) if git_dirs is None else git_dirs
    out: list[str] = []
    seen: set[str] = set()
    for p in raw:
        if not p:
            continue
        key = os.path.realpath(p)
        if key not in seen and os.path.exists(p):
            seen.add(key)
            out.append(p)
    return out


# --- OpenCode adapter ---


def _is_under(path: str, root: str, resolve: bool = True) -> bool:
    """True when path is inside root (inclusive); resolve=True handles symlinks like /home -> /var/home."""
    norm = os.path.realpath if resolve else os.path.abspath
    try:
        return os.path.commonpath([norm(path), norm(root)]) == norm(root)
    except ValueError:
        return False


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def make_mask_file() -> str:
    """An empty read-only regular file to overlay on denied paths and sockets."""
    fd, path = tempfile.mkstemp(prefix="delegate-mask-")
    os.close(fd)
    os.chmod(path, 0o444)
    return path


# why: agy 1.6.1 names four workspace customization roots (embedded guide: `.agents/`, or `.agent/`, `_agents/`,
# `_agent/`); only `.agents` and `_agents` were seen loading live, the others are masked defensively
AGY_WORKSPACE_ROOTS = (".agents", ".agent", "_agents", "_agent")
# (name under a root, content of the empty file bound over it; None = an empty directory)
AGY_WORKSPACE_NAMES = (
    ("mcp_config.json", '{"mcpServers": {}}\n'),
    ("hooks.json", "{}\n"),
    ("plugins.json", "{}\n"),
    ("skills.json", "{}\n"),
    ("plugins", None),
)
AGY_WORKSPACE_MASKS = tuple((f"{root}/{name}", content) for root in AGY_WORKSPACE_ROOTS for name, content in AGY_WORKSPACE_NAMES)


def make_empty_mcp_file(content: str = '{"mcpServers": {}}\n') -> str:
    """A read-only file holding an empty config, to bind over a workspace mcp_config.json or hooks.json."""
    fd, path = tempfile.mkstemp(prefix="delegate-mcp-")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.chmod(path, 0o444)
    atexit.register(_remove_quietly, path)
    return path


def make_empty_dir() -> str:
    """An empty read-only directory, to bind over a workspace plugin directory."""
    path = tempfile.mkdtemp(prefix="delegate-mcp-dir-")
    os.chmod(path, 0o555)
    atexit.register(_remove_quietly_dir, path)
    return path


def _remove_quietly_dir(path: str) -> None:
    try:
        os.rmdir(path)
    except FileNotFoundError:
        pass


def _node_package_root(path: str) -> str | None:
    """Nearest node_modules/<pkg> (or @scope/<pkg>) directory enclosing path, if any."""
    parts = os.path.abspath(path).split(os.sep)
    if "node_modules" not in parts:
        return None
    idx = len(parts) - 1 - parts[::-1].index("node_modules")
    if idx + 1 >= len(parts):
        return None
    end = idx + 3 if parts[idx + 1].startswith("@") else idx + 2
    if end > len(parts):
        return None
    return os.sep.join(parts[:end])


def _shebang_interpreter(path: str) -> str | None:
    """Interpreter binary path from a script's #! line, resolving `env` targets via PATH."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read(256)
    except OSError:
        return None
    if not raw.startswith(b"#!"):
        return None
    line = raw.splitlines()[0][2:].decode("utf-8", errors="replace").strip()
    if not line:
        return None
    try:
        tokens = shlex.split(line)
    except ValueError:
        tokens = line.split()
    if not tokens:
        return None
    interp = tokens[0]
    if os.path.basename(interp) == "env":
        cmd = next((t for t in tokens[1:] if not t.startswith("-")), None)
        return shutil.which(cmd) if cmd else None
    return interp


def _home_ro_binds(home: str, binary: str | None) -> list[str]:
    """Minimal read-only paths inside home needed to execute binary and its shebang interpreter."""
    if not binary:
        return []
    resolved = binary if (os.path.isabs(binary) or os.sep in binary) else shutil.which(binary)
    if not resolved or not os.path.exists(resolved):
        return []
    real_bin = os.path.realpath(resolved)
    candidates = [os.path.abspath(resolved), real_bin]
    interp = _shebang_interpreter(real_bin)
    if interp:
        candidates += [os.path.abspath(interp), os.path.realpath(interp)]
    home_real = os.path.realpath(home)
    binds: list[str] = []
    seen: set[str] = set()
    for cand in candidates:
        if not _is_under(cand, home_real) or os.path.realpath(cand) == home_real:
            continue
        pkg = _node_package_root(cand)
        if pkg and _is_under(pkg, home_real) and os.path.realpath(pkg) != home_real:
            target = pkg
        else:
            parent = os.path.dirname(cand)
            target = cand if os.path.realpath(parent) == home_real else parent
        if target not in seen and os.path.exists(target):
            seen.add(target)
            binds.append(target)
    return binds


def sandbox_prefix(
    cwd: str,
    plan: dict | None,
    write: bool = True,
    home: str | None = None,
    bwrap: str = "bwrap",
    tmp: bool = True,
    git_dirs: tuple[str, ...] | list[str] | None = None,
    binary: str | None = None,
    mask_file: str | None = None,
    xdg_runtime_dir: str | None = None,
    docker_sockets: tuple[str, ...] | list[str] | None = None,
    state_dirs: tuple[str, ...] | list[str] = OPENCODE_STATE_DIRS,
    extra_args: list[str] | tuple = (),
) -> list[str]:
    """Bubblewrap argv holding an engine to its scope while isolating $HOME and keeping .git read-only.

    state_dirs are the engine's own auth and state directories under $HOME, bound writable when present;
    extra_args are bubblewrap arguments placed right after them (agy's state directory layout).
    """
    home = os.path.abspath(home or os.path.expanduser("~"))
    cmd = [
        bwrap,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--unshare-pid",
        "--die-with-parent",
        "--chdir",
        cwd,
    ]
    if tmp and not _is_under(cwd, "/tmp"):
        cmd += ["--tmpfs", "/tmp"]
    mask_path = mask_file

    def mask() -> str:
        nonlocal mask_path
        if mask_path is None:
            mask_path = make_mask_file()
            atexit.register(_remove_quietly, mask_path)
        return mask_path

    xdg = os.environ.get("XDG_RUNTIME_DIR") if xdg_runtime_dir is None else xdg_runtime_dir
    if (
        xdg
        and os.path.isdir(xdg)
        and not _is_under("/run/systemd", xdg)
        and not _is_under("/run/systemd", xdg, resolve=False)
        and os.path.realpath(xdg) != os.sep
        and not _is_under(cwd, xdg)
        and not _is_under(cwd, xdg, resolve=False)
        and not _is_under(xdg, cwd)
        and not _is_under(xdg, cwd, resolve=False)
    ):
        cmd += ["--tmpfs", xdg]
    sockets = ("/var/run/docker.sock", "/run/docker.sock") if docker_sockets is None else docker_sockets
    seen_sockets: set[str] = set()
    for sock in sockets:
        # why: bwrap cannot create a mount target through a symlinked parent (/var/run -> /run) on some hosts
        real = os.path.realpath(sock)
        if real in seen_sockets or not os.path.exists(real):
            continue
        seen_sockets.add(real)
        cmd += ["--ro-bind", mask(), real]
    home_under_cwd = _is_under(home, cwd) or _is_under(home, cwd, resolve=False)
    isolate_home = os.path.isdir(home) and os.path.realpath(home) != os.sep and not home_under_cwd
    if isolate_home:
        cmd += ["--tmpfs", home]
        for path in _home_ro_binds(home, binary):
            cmd += ["--ro-bind", path, path]
        cwd_under_home = _is_under(cwd, home) or _is_under(cwd, home, resolve=False)
        if cwd_under_home and not (write and plan is None):
            cmd += ["--ro-bind", cwd, cwd]
    for rel in state_dirs:
        path = os.path.join(home, rel)
        if os.path.isdir(path):
            cmd += ["--bind", path, path]
    cmd += list(extra_args)
    if write:
        paths = [cwd] if plan is None else [os.path.join(cwd, p) for p in plan["write"] + plan["outputs"]]
        for path in paths:
            if not os.path.exists(path):
                if "." in os.path.basename(path):
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    open(path, "a", encoding="utf-8").close()
                else:
                    os.makedirs(path, exist_ok=True)
            cmd += ["--bind", path, path]
    # why: bind .git paths read-only *after* writable binds so even an unscoped run cannot commit/push
    for gpath in resolve_git_dirs(cwd, git_dirs):
        cmd += ["--ro-bind", gpath, gpath]
    for rel in (plan or {}).get("deny_read", []):
        path = os.path.join(cwd, rel)
        if os.path.isdir(path):
            cmd += ["--tmpfs", path]
        elif os.path.exists(path):
            cmd += ["--ro-bind", mask(), path]
    return cmd


def opencode_command(
    opencode: str,
    spec: dict,
    prompt: str,
    cwd: str,
    write: bool = True,
    plan: dict | None = None,
    sandbox: bool = True,
    bwrap: str = "bwrap",
    session: str | None = None,
    git_dirs: tuple[str, ...] | list[str] | None = None,
    home: str | None = None,
    mask_file: str | None = None,
) -> list[str]:
    """OpenCode run argv, wrapped in bubblewrap unless --no-sandbox."""
    model = spec["model"]
    if spec.get("effort"):
        model = f"{model.split('#', 1)[0]}#{spec['effort']}"
    cmd = [opencode, "run", "--standalone", "--auto", "--format", "json", "--archived", "-m", model]
    cmd += (["-s", session] if session else []) + [prompt]
    if not sandbox:
        return cmd
    return (
        sandbox_prefix(
            cwd, plan, write, home=home, bwrap=bwrap, git_dirs=git_dirs, binary=opencode, mask_file=mask_file
        )
        + cmd
    )


def parse_opencode_events(stdout: str) -> dict:
    """Usage, tool calls, session id and final text from `opencode run --format json`."""
    usage = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}
    cost, tools, turns, text, session, error, retry_after = 0.0, 0, 0, "", None, None, None
    for line in stdout.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        session = session or e.get("sessionID")
        part, kind = e.get("part") or {}, e.get("type")
        if kind == "step_finish":
            t = part.get("tokens") or {}
            usage["input_tokens"] += t.get("input", 0)
            usage["cached_tokens"] += (t.get("cache") or {}).get("read", 0)
            usage["output_tokens"] += t.get("output", 0) + t.get("reasoning", 0)
            cost += part.get("cost") or 0
            turns += 1
        elif kind == "tool_use":
            tools += 1
        elif kind == "text":
            text = part.get("text", text)
        elif kind == "error":
            err = e.get("error") or {}
            error = " ".join(x for x in (err.get("type"), err.get("message")) if x) or error
            retry_after = (err.get("retryAfterMs") or 0) / 1000 or retry_after
    return {
        **usage,
        "cost_usd": cost,
        "turns": turns,
        "tool_calls": tools,
        "session_id": session,
        "text": text,
        "error": error,
        "retry_after": retry_after,
    }


# --- Codex adapter ---


def toml_value(value) -> str:
    """A TOML inline value for a `codex -c` override."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {toml_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value)


def filesystem_profile(cwd: str, plan: dict, write: bool = True) -> dict:
    """[permissions.delegate.filesystem] for a Codex scope plan."""
    tree = {}
    if write:
        for p in plan["write"] + plan["outputs"]:
            tree[p] = "write"
    for p in plan["deny_read"]:
        tree[p] = "deny"
    fs: dict = {":root": "read", ":tmpdir": "write", ":slash_tmp": "write"}
    if tree:
        fs[cwd] = tree
    return fs


def codex_command(
    codex: str,
    spec: dict,
    prompt: str,
    cwd: str,
    write: bool = True,
    plan: dict | None = None,
    check: str | None = None,
    schema: str | None = None,
    session: str | None = None,
) -> list[str]:
    """`codex exec` (or `codex exec resume`) argv."""
    cmd = [
        codex,
        "exec",
        "-C",
        cwd,
        "--json",
        "-m",
        spec["model"],
        "-c",
        f"model_reasoning_effort={toml_value(spec['effort'])}",
        "-c",
        'approval_policy="never"',
    ]
    if plan is None:
        cmd += ["-s", "workspace-write" if write else "read-only"]
    else:
        cmd += [
            "-c",
            f"default_permissions={toml_value(PROFILE)}",
            "-c",
            f"permissions.{PROFILE}.filesystem={toml_value(filesystem_profile(cwd, plan, write))}",
            "-c",
            f"permissions.{PROFILE}.network.enabled={toml_value(False)}",
        ]
    if check:
        server = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_check_mcp.py")
        key = f"mcp_servers.{CODEX_CHECK_SERVER}"
        cmd += [
            "-c",
            f"{key}.command={toml_value(sys.executable)}",
            "-c",
            f"{key}.args={toml_value([server, cwd, check])}",
            "-c",
            f'{key}.default_tools_approval_mode="approve"',
        ]
    if schema:
        cmd += ["--output-schema", schema]
    cmd.append(prompt)
    return codex_resume(cmd, session, prompt) if session else cmd


def codex_resume(cmd: list[str], session: str, prompt: str) -> list[str]:
    """`codex exec resume` keeping model, effort, profile and check server from cmd."""
    out, rest, i = cmd[:2] + ["resume"], cmd[2:-1], 0
    while i < len(rest):
        if rest[i] == "-C":
            i += 2
            continue
        if rest[i] == "-s":
            out += ["-c", f"sandbox_mode={toml_value(rest[i + 1])}"]
            i += 2
            continue
        out.append(rest[i])
        i += 1
    return out + [session, prompt]


def parse_codex_events(stdout: str) -> dict:
    """Usage, tool calls, thread id and final message from `codex exec --json`."""
    usage = {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}
    tools, text, thread, error = 0, "", None, None
    for line in stdout.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind, item = e.get("type"), e.get("item") or {}
        if kind == "thread.started":
            thread = e.get("thread_id")
        elif kind in ("error", "turn.failed"):
            error = e.get("message") or (e.get("error") or {}).get("message") or error
        elif kind == "turn.completed":
            u = e.get("usage") or {}
            usage["input_tokens"] += u.get("input_tokens", 0)
            usage["cached_tokens"] += u.get("cached_input_tokens", 0)
            usage["output_tokens"] += u.get("output_tokens", 0)
        elif kind == "item.completed":
            if item.get("type") == "agent_message":
                text = item.get("text", "")
            elif item.get("type") in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
                tools += 1
    return {
        **usage,
        "cost_usd": None,
        "turns": None,
        "tool_calls": tools,
        "session_id": thread,
        "text": text,
        "error": error,
        "retry_after": None,
    }


# --- Claude Code adapter ---


def path_rule(tool: str, cwd: str, rel: str) -> str:
    """Permission rule for one repository path: subtree for directories, exact path for files."""
    path = os.path.join(cwd, rel)
    return f"{tool}(/{path}/**)" if os.path.isdir(path) else f"{tool}(/{path})"


def claude_check_mcp(cwd: str, command: str) -> str:
    """`--mcp-config` JSON for Claude's `run_check` server."""
    server = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_check_mcp.py")
    return json.dumps(
        {"mcpServers": {CLAUDE_CHECK_SERVER: {"command": sys.executable, "args": [server, cwd, command]}}},
        separators=(",", ":"),
    )


def claude_sandbox_settings(
    cwd: str,
    git_dirs: tuple[str, ...] | list[str] | None = None,
    write: bool = True,
    domains: tuple[str, ...] | list[str] = (),
    plan: dict | None = None,
    check: bool = False,
) -> dict:
    """Claude Code `--settings` restricting writes, network, and git commits."""
    deny_write = resolve_git_dirs(cwd, git_dirs)
    if not write:
        deny_write.append(cwd)
    deny = ["WebFetch", "WebSearch", "Bash(git commit *)", "Bash(git push *)"]
    deny += [f"Edit(/{p}/**)" if os.path.isdir(p) else f"Edit(/{p})" for p in deny_write]
    allow = []
    if plan is not None:
        deny_write += [os.path.join(cwd, p) for p in plan["deny_write"]]
        if write:
            allow += [path_rule("Edit", cwd, p) for p in plan["write"] + plan["outputs"]]
        deny += [path_rule("Read", cwd, p) for p in plan["deny_read"]]
    if check:
        allow.append(CLAUDE_CHECK_TOOL)
    permissions: dict = {"deny": deny}
    if allow:
        permissions["allow"] = allow
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": list(domains), "strictAllowlist": True},
            "filesystem": {"denyWrite": deny_write},
        },
        "permissions": permissions,
    }


def claude_command(
    claude: str,
    spec: dict,
    prompt: str,
    cwd: str,
    write: bool = True,
    mode: str = "auto",
    plan: dict | None = None,
    domains: tuple[str, ...] | list[str] = (),
    check: str | None = None,
    budget: float | None = None,
    session: str | None = None,
    git_dirs: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    """`claude -p` argv with sandbox settings and stream-json output."""
    if write and mode not in WRITE_MODES:
        raise ValueError(f"permission mode {mode!r} is not one of {sorted(WRITE_MODES)}")
    effective_mode = "plan" if not write else ("dontAsk" if plan is not None else mode)
    settings = claude_sandbox_settings(
        cwd, git_dirs=git_dirs, write=write, domains=domains, plan=plan, check=bool(check)
    )
    cmd = [
        claude,
        "-p",
        "--model",
        spec["model"],
        "--effort",
        spec["effort"],
        "--permission-mode",
        effective_mode,
        "--strict-mcp-config",
        "--settings",
        json.dumps(settings, separators=(",", ":")),
        "--permission-prompts",
        "none",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    if check:
        cmd += ["--mcp-config", claude_check_mcp(cwd, check)]
    if budget:
        cmd += ["--max-budget-usd", str(budget)]
    if session:
        cmd += ["--resume", session]
    cmd.append(prompt)
    return cmd


def parse_claude_events(stdout: str) -> dict:
    """Usage, cost, turns, tool calls, session id and result text from `claude -p --output-format stream-json`."""
    events = []
    for line in stdout.splitlines():
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    final = next((e for e in reversed(events) if e.get("type") == "result"), {})
    usage = final.get("usage") or {}
    tools = sum(
        1
        for e in events
        if e.get("type") == "assistant"
        for c in (e.get("message") or {}).get("content") or []
        if c.get("type") == "tool_use"
    )
    cached = usage.get("cache_read_input_tokens", 0)
    prompt = usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0) + cached
    is_error = bool(final.get("is_error"))
    result_text = final.get("result", "")
    return {
        "input_tokens": prompt,
        "cached_tokens": cached,
        "output_tokens": usage.get("output_tokens", 0),
        "cost_usd": final.get("total_cost_usd"),
        "turns": final.get("num_turns"),
        "tool_calls": tools,
        "session_id": final.get("session_id"),
        "text": result_text,
        "error": (result_text or "claude returned error") if is_error else None,
        "retry_after": None,
    }


# --- Antigravity CLI (agy) adapter ---

AGY_EFFORT_SUFFIX = re.compile(r"-(none|low|medium|high|xhigh|max)$")
AGY_DENIAL = re.compile(r"headless mode cannot prompt for|auto-denied", re.IGNORECASE)
# why: shared with delegate.FAILURE_KINDS so a sign-in failure is recognised the same way everywhere
AUTH_FAILURE = re.compile(
    r"authentication (required|failed)|not signed in|sign in to|not logged into antigravity", re.IGNORECASE
)
AGY_LOGIN_HINT = (
    "the sandboxed run reads a file token from ~/.gemini/antigravity-cli, not the desktop keyring: "
    "run `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login` once"
)
# why: environment for every agy run; the sandboxed run cannot reach the keyring over D-Bus
AGY_ENV = {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}
AGY_SANDBOX_ENV = {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}
# why: the allowed git commands must not start a pager, an external diff or a host-configured helper
AGY_GIT_ENV = {"GIT_PAGER": "cat", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
AGY_GIT_UNSET = ("GIT_EXTERNAL_DIFF",)
# The file token written by `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login` (agy 1.6.1).
AGY_TOKEN_NAME = "antigravity-oauth-token-unified"
# why: a later agy may rename the token file; then it is found by content, or DELEGATE_AGY_TOKEN_FILE names it
AGY_TOKEN_MARKERS = (b"refresh_token", b"refreshToken")
AGY_TOKEN_MAX_BYTES = 65536
AGY_TOKEN_SKIP = {"settings.json", "conversation_summaries.db", "installation_id"}
# Read-only commands an agy run may use inside bubblewrap, matched by agy as token prefixes.
# why: only tools with no exec, pager or output-file option; git grep -O, find -exec and rg --pre run programs,
# and an allow rule makes agy skip its own safety review, so they are left out (grep -r and agy's tools search)
AGY_READ_COMMANDS = (
    "git status",
    "git diff",
    "git log",
    "git show",
    "git ls-files",
    "ls",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
)
# why: deny wins over allow in agy; the git ones back up AGY_GIT_ENV for the allowed git commands
# why: git writes or runs programs through these options; match them after git, whatever quotes or blanks precede them
AGY_GIT_WRITE_OPTIONS = ("--output", "--ext", "--textc")
AGY_DENY_PATTERNS = tuple(f"[\\s\\S]*\\bgit\\b[\\s\\S]*{opt}[\\s\\S]*" for opt in AGY_GIT_WRITE_OPTIONS)
AGY_DENY_COMMANDS = (
    "command(git commit)",
    "command(git push)",
    *(f"command(regex:{p})" for p in AGY_DENY_PATTERNS),
)


def agy_model(spec: dict) -> tuple[str, str | None]:
    """(model, --effort value) for agy: an effort replaces the model's effort suffix, or else goes to --effort."""
    model, effort = spec["model"], spec.get("effort")
    if not effort:
        return model, None
    if AGY_EFFORT_SUFFIX.search(model):
        return AGY_EFFORT_SUFFIX.sub(f"-{effort}", model), None
    return model, effort


def agy_check_rule(check: str | None) -> str | None:
    """`command(<check>)` allow rule, or None when agy's `action(target)` syntax cannot hold the check safely.

    A ')' or '(' inside the target could end the rule early and allow a shorter prefix than the check, a newline
    could split it, and '*' or a leading 'regex:' would widen it into a pattern, so such a check gets no rule:
    agy cannot run it, delegate still runs it after each round.
    """
    if not check or any(c in check for c in "()*\n\r") or check.startswith("regex:"):
        return None
    # why: a deny rule wins, so a check it matches would be soft-denied; leave it to delegate
    if any(re.fullmatch(p, check) for p in AGY_DENY_PATTERNS):
        return None
    return f"command({check})"


def agy_state_dir(home: str | None = None) -> str:
    return os.path.join(os.path.abspath(home or os.path.expanduser("~")), AGY_STATE_DIRS[0])


def agy_token_files(home: str | None = None, env=None) -> list[str]:
    """The agy file token(s) in ~/.gemini/antigravity-cli, written by `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login`."""
    env = os.environ if env is None else env
    state = agy_state_dir(home)
    explicit = env.get("DELEGATE_AGY_TOKEN_FILE")
    if explicit:
        path = explicit if os.path.isabs(explicit) else os.path.join(state, explicit)
        # why: the token is copied into the sandbox, so the override must not point at any other host file
        inside = _is_under(path, state) and os.path.realpath(path) != os.path.realpath(state)
        return [path] if inside and os.path.isfile(path) else []
    known = os.path.join(state, AGY_TOKEN_NAME)
    if os.path.isfile(known) and not os.path.islink(known):
        return [known]
    if not os.path.isdir(state):
        return []
    found = []
    for name in sorted(os.listdir(state)):
        path = os.path.join(state, name)
        if name in AGY_TOKEN_SKIP or name.endswith((".db", ".log")) or os.path.islink(path):
            continue
        try:
            if not os.path.isfile(path) or os.path.getsize(path) > AGY_TOKEN_MAX_BYTES:
                continue
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        if any(marker in data for marker in AGY_TOKEN_MARKERS):
            found.append(path)
    return found


AGY_STAGE = ".delegate-agy-stage"
AGY_STAGE_MAX_BYTES = 64 << 20
# Subdirectories agy writes per conversation (resume, plans): bound from the run's private box (agy_box_open),
# never from the host; only the run's own conversation is copied back, validated (agy_copy_back).
AGY_PRIVATE_DIRS = ("conversations", "brain")
# why: delegate before #77 bound these host dirs writable; agy_recover still cleans what such a killed run left
AGY_RW_DIRS = AGY_PRIVATE_DIRS
# Subdirectories agy writes but nothing needs kept: an empty tmpfs each run (media_cas can grow large).
AGY_SCRATCH_DIRS = ("log", "crashes", "media_cas")
# Subdirectories agy reads and rewrites (default project ID, conversation metadata): copied in, writes discarded.
AGY_COPY_DIRS = ("cache", "implicit", "presence")
# Names host agy loads as config or code: never copied back from a run, and the run fails naming them.
AGY_RW_DENY_NAMES = (
    "hooks.json",
    "plugin.json",
    "plugins.json",
    "mcp_config.json",
    "mcp.json",
    ".mcp.json",
    "settings.json",
    "sidecar.json",
    "sidecars.json",
    "skills.json",
    "rules.json",
    "agents.json",
)
AGY_RW_DENY_SUFFIXES = (".so",)
AGY_SECRET_KEYS = ("access_token", "refresh_token", "id_token")


def _agy_staged(path: str) -> bool:
    """Top-level state files copied into the sandbox, never mounted: the token, settings and the SQLite db."""
    return os.path.isfile(path) and not os.path.islink(path) and os.path.getsize(path) <= AGY_STAGE_MAX_BYTES


def agy_state_layout(home: str | None = None, stage: str | None = None, box: str | None = None) -> list[str]:
    """bubblewrap arguments that rebuild ~/.gemini/antigravity-cli as a tmpfs directory no host path is writable in.

    AGY_PRIVATE_DIRS are bound from the run's box (agy_box_open), or get an empty tmpfs without one, so nothing the
    sandbox writes there reaches the host; AGY_SCRATCH_DIRS get an empty tmpfs and AGY_COPY_DIRS a discarded copy
    from the stage; every other subdirectory (bin, builtin, plugin_data, updater, unknown future ones) is bound
    read-only, because host agy runs code from them outside any sandbox. Relative symlinks are recreated. Top-level
    files, the token and conversation_summaries.db among them, are copied in from the private stage as regular
    files: agy's token rename stays inside one filesystem, and the WAL-mode db never shares a host file with a
    sandbox WAL.
    """
    state = agy_state_dir(home)
    if not os.path.isdir(state):
        return []
    args = ["--tmpfs", state]
    for name in sorted(os.listdir(state)):
        path = os.path.join(state, name)
        if name in AGY_PRIVATE_DIRS:
            continue  # why: whatever the host has there (a symlink included), the sandbox gets the box
        if os.path.islink(path):
            target = os.readlink(path)
            if not os.path.isabs(target) and ".." not in target.split(os.sep):
                args += ["--symlink", target, path]
        elif name in AGY_SCRATCH_DIRS and os.path.isdir(path):
            args += ["--tmpfs", path]
        elif name in AGY_COPY_DIRS and os.path.isdir(path):
            continue  # why: the stage carries a copy; the wrapper's cp recreates it on the state tmpfs
        elif os.path.isdir(path):
            args += ["--ro-bind", path, path]
    for name in AGY_PRIVATE_DIRS:
        path = os.path.join(state, name)
        args += ["--bind", os.path.join(box, name), path] if box else ["--tmpfs", path]
    if stage:
        args += ["--ro-bind", stage, agy_stage_path(home)]
    return args


def agy_stage_path(home: str | None = None) -> str:
    return os.path.join(os.path.abspath(home or os.path.expanduser("~")), AGY_STAGE)


def agy_state_stage(home: str | None = None, env: dict | None = None) -> str:
    """A private 0700 dir with 0600 copies of the top-level state files the sandbox gets as regular files.

    Lives in $XDG_RUNTIME_DIR (agy_runtime_dir: a per-user tmpfs, required), so a killed run leaves no copy on disk. The host token
    is never mounted; agy refreshes into the sandbox's copy, which is discarded after the run (Google refresh
    tokens do not rotate, so the host file stays valid). Removed again if a copy fails.
    """
    runtime = agy_runtime_dir(env)
    state = agy_state_dir(home)
    tmp = tempfile.mkdtemp(prefix="delegate-agy-stage-", dir=runtime)
    try:
        os.chmod(tmp, 0o700)
        files = []
        for name in sorted(os.listdir(state)) if os.path.isdir(state) else []:
            path = os.path.join(state, name)
            if name in AGY_COPY_DIRS and os.path.isdir(path) and not os.path.islink(path):
                for dirpath, dirnames, filenames in os.walk(path):
                    dirnames[:] = sorted(d for d in dirnames if not os.path.islink(os.path.join(dirpath, d)))
                    files += [os.path.relpath(os.path.join(dirpath, f), state) for f in sorted(filenames)]
            elif _agy_staged(path):
                files.append(name)
        for rel in files:
            path = os.path.join(state, rel)
            if not _agy_staged(path):
                continue
            os.makedirs(os.path.dirname(os.path.join(tmp, rel)), mode=0o700, exist_ok=True)
            fd = os.open(os.path.join(tmp, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with open(path, "rb") as src, os.fdopen(fd, "wb") as dst:
                shutil.copyfileobj(src, dst)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return tmp


def agy_token_secrets(stage: str | None, home: str | None = None, env: dict | None = None) -> tuple[str, ...]:
    """Token strings from the staged token files, for redaction: the allowed `cat` can read the copy."""
    if not stage:
        return ()
    names = {os.path.basename(p) for p in agy_token_files(home, env=env)}
    found: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in AGY_SECRET_KEYS and isinstance(item, str) and len(item) >= 8:
                    found.add(item)
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for name in sorted(names):
        path = os.path.join(stage, name)
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                raw = fh.read()
        except OSError:
            continue
        try:
            walk(json.loads(raw))
        except ValueError:
            pass
        found.update(re.findall(r"ya29\.[\w.-]{8,}|1//[\w.-]{8,}", raw))
    return tuple(sorted(found))


# --- agy run-private conversation state ---

# agy conversation ids are lowercase UUIDs (agy 1.6.1); anything else is refused before it names a path.
AGY_CONVERSATION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The agy version AGY_DB_SCHEMA was read from; a sandboxed run refuses any other one (agy_version_drift), because
# a new agy may migrate its schema and then every copy-back would be refused after the model round.
AGY_DB_SCHEMA_VERSION = "1.6.1"
# Re-pin after an agy update: run `python3 skills/delegate/scripts/agy_schema.py <db>` on a conversation db the
# installed agy wrote in a session you started (it prints these rows read-only from a copy), have a human review the
# SQL of every added row, paste the rows here and set AGY_DB_SCHEMA_VERSION.
# The sqlite_schema rows (type, name, tbl_name, sql) of every conversation db agy 1.6.1 writes, read from real ones.
# why: a run could add a trigger, view, virtual table or column default that host agy then executes on resume;
# a copied-back db may hold only these rows, or those of the host copy it resumed.
AGY_DB_SCHEMA = frozenset(
    {
        ("index", "idx_steps_status", "steps", "CREATE INDEX `idx_steps_status` ON `steps`(`status`)"),
        ("index", "idx_steps_step_type", "steps", "CREATE INDEX `idx_steps_step_type` ON `steps`(`step_type`)"),
        ("index", "sqlite_autoindex_trajectory_meta_1", "trajectory_meta", None),
        ("index", "sqlite_autoindex_trajectory_metadata_blob_1", "trajectory_metadata_blob", None),
        (
            "table",
            "battle_mode_infos",
            "battle_mode_infos",
            "CREATE TABLE `battle_mode_infos` (`idx` integer,`data` blob,PRIMARY KEY (`idx`))",
        ),
        (
            "table",
            "executor_metadata",
            "executor_metadata",
            "CREATE TABLE `executor_metadata` (`idx` integer,`data` blob,PRIMARY KEY (`idx`))",
        ),
        (
            "table",
            "gen_metadata",
            "gen_metadata",
            "CREATE TABLE `gen_metadata` (`idx` integer,`data` blob,`size` integer NOT NULL DEFAULT 0,PRIMARY KEY (`idx`))",
        ),
        (
            "table",
            "parent_references",
            "parent_references",
            "CREATE TABLE `parent_references` (`idx` integer,`data` blob,PRIMARY KEY (`idx`))",
        ),
        (
            "table",
            "steps",
            "steps",
            "CREATE TABLE `steps` (`idx` integer,`step_type` integer NOT NULL DEFAULT 0,`status` integer NOT NULL "
            "DEFAULT 0,`has_subtrajectory` numeric NOT NULL DEFAULT false,`metadata` blob,`error_details` blob,"
            "`permissions` blob,`task_details` blob,`render_info` blob,`step_payload` blob,`step_format` integer "
            "NOT NULL DEFAULT 0,PRIMARY KEY (`idx`))",
        ),
        (
            "table",
            "trajectory_meta",
            "trajectory_meta",
            "CREATE TABLE `trajectory_meta` (`trajectory_id` text,`cascade_id` text,`trajectory_type` integer,"
            "`source` integer,PRIMARY KEY (`trajectory_id`))",
        ),
        (
            "table",
            "trajectory_metadata_blob",
            "trajectory_metadata_blob",
            'CREATE TABLE `trajectory_metadata_blob` (`id` text DEFAULT "main",`data` blob,PRIMARY KEY (`id`))',
        ),
    }
)
# The files of one conversation in conversations/; -shm is SQLite's rebuildable index and never copied.
AGY_DB_SUFFIXES = (".db", ".db-wal")
AGY_BOX_MAX_BYTES = 256 << 20
AGY_BOX_MAX_FILES = 10000
AGY_BOX_MAX_DEPTH = 32
_AGY_FLOCK = "hhqqi"  # struct flock on Linux: l_type, l_whence, l_start, l_len, l_pid


class AgyStateError(RuntimeError):
    """A conversation cannot be staged into, or copied back out of, a run's private box."""


class AgyBox:
    """A run's private agy state: `conversations/` and `brain/` bound writable into the sandbox (agy_state_layout).

    session is the conversation the run owns, the only one agy_copy_back() copies to the host; host maps each
    conversation staged for resume to the stat keys of its host files at staging, so a change on the host during
    the run (an interactive agy session, `agy conversations compact`) is never overwritten.
    """

    def __init__(self, path: str, home: str | None = None):
        self.path = path
        self.home = home
        self.session: str | None = None
        self.host: dict[str, dict] = {}
        self.schemas: dict[str, frozenset] = {}
        self.agy_version: str | None = None
        self.host_extra: list[str] = []
        self.reported: set[str] = set()


class AgyCopyBack(tuple):
    """agy_copy_back()'s result: copied (host paths written), refused (validation problems: nothing was copied),
    kept (a host copy left as it was) and failed (an install error after `copied` was written)."""

    def __new__(cls, copied=(), refused=(), kept=(), failed=()):
        return super().__new__(cls, (list(copied), list(refused), list(kept), list(failed)))

    copied = property(lambda self: self[0])
    refused = property(lambda self: self[1])
    kept = property(lambda self: self[2])
    failed = property(lambda self: self[3])


def _agy_lstat_key(dir_fd: int | None, name: str) -> list | None:
    if dir_fd is None:
        return None
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    return [st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _agy_host_keys(conv_fd: int | None, conv: str) -> dict:
    keys = {suffix: _agy_lstat_key(conv_fd, conv + suffix) for suffix in AGY_DB_SUFFIXES}
    wal = keys[".db-wal"]
    if wal is not None and stat.S_ISREG(wal[1]) and wal[2] == 0:
        keys[".db-wal"] = None  # why: SQLite creates and drops an empty WAL on any open; it holds no change
    return keys


def _agy_locked(dir_fd: int, name: str) -> bool:
    """True when another process holds a POSIX lock on `name` (SQLite does while a connection is open).

    why: F_GETLK only reads the lock table; the file is opened read-only and never changed. A symlink or special
    file counts as in use, so nothing ever acts on it.
    """
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        probe = struct.pack(_AGY_FLOCK, fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
        return struct.unpack(_AGY_FLOCK, fcntl.fcntl(fd, fcntl.F_GETLK, probe))[0] != fcntl.F_UNLCK
    finally:
        os.close(fd)


def _agy_in_use(conv_fd: int, conv: str) -> bool:
    return any(_agy_locked(conv_fd, conv + suffix) for suffix in (".db", ".db-wal", ".db-shm"))


def _agy_subdir(dir_fd: int, name: str, create: bool = False) -> int | None:
    """An fd for the directory `name` in `dir_fd`, never through a symlink; None when it is missing."""
    try:
        return _agy_open_dir(name, dir_fd)
    except FileNotFoundError:
        if not create:
            return None
    try:
        os.mkdir(name, 0o700, dir_fd=dir_fd)
    except FileExistsError:
        pass
    return _agy_open_dir(name, dir_fd)


def _agy_refusal(name: str, st: os.stat_result) -> str | None:
    """Why an entry of a run's conversation must not reach the host, or None."""
    mode = st.st_mode
    if name in AGY_RW_DENY_NAMES or name.endswith(AGY_RW_DENY_SUFFIXES):
        return "a name host agy loads as config or code"
    if stat.S_ISLNK(mode):
        return "a symlink"
    if stat.S_ISDIR(mode):
        return None
    if not stat.S_ISREG(mode):
        return "not a regular file"
    if mode & 0o111:
        return "executable"
    return None


class _AgyBudget:
    def __init__(self):
        self.bytes, self.files = AGY_BOX_MAX_BYTES, AGY_BOX_MAX_FILES

    def take(self, label: str) -> None:
        self.files -= 1
        if self.files < 0:
            raise AgyStateError(f"{label}: more than {AGY_BOX_MAX_FILES} files in one conversation")


def _agy_copy_file(src_fd: int, dst_dir_fd: int, name: str, budget: _AgyBudget, label: str) -> None:
    """Copy the open regular file `src_fd` to a new file `name` (O_CREAT | O_EXCL, mode 0600) in `dst_dir_fd`."""
    budget.take(label)
    dst = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dst_dir_fd)
    try:
        while True:
            chunk = os.read(src_fd, 1 << 20)
            if not chunk:
                break
            budget.bytes -= len(chunk)
            if budget.bytes < 0:
                raise AgyStateError(f"{label}: the conversation is larger than {AGY_BOX_MAX_BYTES >> 20} MiB")
            os.write(dst, chunk)
    finally:
        os.close(dst)


def _agy_open_error(dir_fd: int, name: str, error: OSError) -> str:
    """Why opening `name` failed, naming a symlink as one (O_NOFOLLOW gives ELOOP, or ENOTDIR with O_DIRECTORY)."""
    try:
        if stat.S_ISLNK((os.lstat(name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(name)).st_mode):
            return "a symlink"
    except OSError:
        pass
    return error.strerror or str(error)


def _agy_copy_entry(src_dir_fd: int, name: str, dst_dir_fd: int, budget, label: str, problems: list, strict: bool) -> None:
    """Copy one regular file by fd; an entry _agy_refusal() names is a problem when strict, else skipped."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=src_dir_fd)
    except FileNotFoundError:
        return
    except OSError as error:
        if strict:
            problems.append(f"{label} ({_agy_open_error(src_dir_fd, name, error)})")
        return
    try:
        st = os.fstat(fd)
        why = _agy_refusal(name, st)
        if why is None and stat.S_ISDIR(st.st_mode):
            why = "a directory"
        if why is None and name.endswith("-wal") and st.st_size == 0:
            return  # why: an empty WAL carries nothing; SQLite recreates it
        if why:
            if strict:
                problems.append(f"{label} ({why})")
            return
        _agy_copy_file(fd, dst_dir_fd, name, budget, label)
    finally:
        os.close(fd)


def _agy_copy_tree(src_fd: int, dst_fd: int, label: str, budget, problems: list, strict: bool, depth: int = 0) -> None:
    if depth > AGY_BOX_MAX_DEPTH:
        raise AgyStateError(f"{label}: nested deeper than {AGY_BOX_MAX_DEPTH} levels")
    for name in sorted(os.listdir(src_fd)):
        path = f"{label}/{name}"
        try:
            st = os.lstat(name, dir_fd=src_fd)
        except FileNotFoundError:
            continue
        why = _agy_refusal(name, st)
        if why:
            if strict:
                problems.append(f"{path} ({why})")
            continue
        if not stat.S_ISDIR(st.st_mode):
            _agy_copy_entry(src_fd, name, dst_fd, budget, path, problems, strict)
            continue
        try:
            child = _agy_open_dir(name, src_fd)
        except OSError as error:
            if strict:
                problems.append(f"{path} ({_agy_open_error(src_fd, name, error)})")
            continue
        try:
            budget.take(path)
            os.mkdir(name, 0o700, dir_fd=dst_fd)
            out = _agy_open_dir(name, dst_fd)
            try:
                _agy_copy_tree(child, out, path, budget, problems, strict, depth + 1)
            finally:
                os.close(out)
        finally:
            os.close(child)


def _agy_copy_conversation(src_fd: int, conv: str, dst_fd: int, strict: bool) -> list[str]:
    """Copy conversations/<conv>.db(-wal) and brain/<conv>/ from the state tree at src_fd into dst_fd, by fd.

    Every entry is opened without following symlinks and checked on the open fd. strict (copy-back) returns each
    entry _agy_refusal() names as a problem; otherwise (staging from the host) such entries are skipped.
    """
    problems: list[str] = []
    budget = _AgyBudget()
    for name in AGY_PRIVATE_DIRS:
        try:
            src = _agy_subdir(src_fd, name)
        except OSError as error:
            if strict:
                problems.append(f"{name} ({_agy_open_error(src_fd, name, error)})")
            continue
        if src is None:
            continue
        dst = _agy_subdir(dst_fd, name, create=True)
        try:
            if name == "conversations":
                for suffix in AGY_DB_SUFFIXES:
                    entry = conv + suffix
                    _agy_copy_entry(src, entry, dst, budget, f"{name}/{entry}", problems, strict)
                continue
            label = f"{name}/{conv}"
            try:
                tree = _agy_open_dir(conv, src)
            except FileNotFoundError:
                continue
            except OSError as error:
                if strict:
                    problems.append(f"{label} ({_agy_open_error(src, conv, error)})")
                continue
            try:
                os.mkdir(conv, 0o700, dir_fd=dst)
                out = _agy_open_dir(conv, dst)
                try:
                    _agy_copy_tree(tree, out, label, budget, problems, strict)
                finally:
                    os.close(out)
            finally:
                os.close(tree)
        finally:
            os.close(src)
            os.close(dst)
    return problems


def _agy_connect(path: str, immutable: bool = False) -> sqlite3.Connection:
    """A connection hardened for a hostile file: defensive mode, no trusted schema, cell size checks.

    immutable opens the file read-only with SQLite's immutable flag: no lock, no WAL and no -shm is opened or created.
    Fails closed (AgyStateError) when this Python's sqlite3 cannot turn defensive mode on (setconfig, 3.12+).
    """
    if not hasattr(sqlite3.Connection, "setconfig") or not hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
        raise AgyStateError("this Python's sqlite3 cannot enable SQLITE_DBCONFIG_DEFENSIVE (needs Python 3.12+)")
    if immutable:
        con = sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro&immutable=1", isolation_level=None, uri=True)
    else:
        con = sqlite3.connect(path, isolation_level=None)
    try:
        con.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA cell_size_check=ON")
    except BaseException:
        con.close()
        raise
    return con


def _agy_schema(con: sqlite3.Connection) -> frozenset:
    return frozenset(tuple(row) for row in con.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema"))


def _agy_schema_problems(rows) -> list[str]:
    """Rows of a host db that a resume must not carry into an allowlist, judged by SQLite's own columns only.

    `rows` are (type, name, tbl_name, sql, rootpage). A trigger or view (by type), a virtual table (type table
    with rootpage 0, which SQLite gives only to virtual tables), and any table or index whose SQL does not start
    with SQLite's canonical `CREATE TABLE `, `CREATE INDEX ` or `CREATE UNIQUE INDEX ` are named; no SQL is parsed.
    """
    bad = []
    for kind, name, _table, sql, rootpage in rows:
        auto = kind == "index" and sql is None and str(name).startswith("sqlite_autoindex_")
        plain = kind == "table" and rootpage and str(sql or "").startswith("CREATE TABLE ")
        plain = plain or (kind == "index" and rootpage and str(sql or "").startswith(("CREATE INDEX ", "CREATE UNIQUE INDEX ")))
        if not (auto or plain):
            bad.append(f"{kind} {name}")
    return bad


def _agy_schema_refusal(rows: frozenset, allowed: frozenset, version: str | None = None) -> str | None:
    """Why a db's schema is refused: any sqlite_schema row not byte-equal to one in `allowed`.

    No SQL is classified: an unknown row may be an agy update or a hostile run, and only a human reading its SQL
    can tell which."""
    bad = sorted((r for r in rows if r not in allowed), key=lambda r: (str(r[0]), str(r[1])))
    if not bad:
        return None
    names = ", ".join(f"{kind} {name}" for kind, name, _table, _sql in bad)[:300]
    return (
        f"schema not in the allowlist for agy {AGY_DB_SCHEMA_VERSION} (installed: {version or 'unknown'}): {names}. "
        "This may be an agy update (review the SQL, then re-pin AGY_DB_SCHEMA with skills/delegate/scripts/agy_schema.py) "
        "or a hostile run: treat the run as untrusted until it is reviewed; its work is left uncommitted"
    )


def _agy_check_db(path: str, allowed: frozenset = AGY_DB_SCHEMA, version: str | None = None) -> str | None:
    """Why the SQLite file at `path` (a private copy) is refused, or None; its WAL is checkpointed into it.

    The first statement on the db reads sqlite_schema, and every row must be byte-equal to one in `allowed`
    (AGY_DB_SCHEMA, plus the rows of the host copy a resume started from): a trigger, view, virtual table, CHECK,
    DEFAULT or expression index a run added would run inside unsandboxed host agy when the conversation is resumed.
    Only the two connection flag pragmas of _agy_connect (trusted_schema=OFF, cell_size_check=ON), which do not read
    the file, run before the exact schema match; no pragma that reads the db, integrity check, table read or
    checkpoint runs before it passes, so no virtual-table module (FTS5's xConnect, xIntegrity) ever runs on a run's
    data; schema loading itself never connects a module.
    """
    try:
        con = _agy_connect(path)
        try:
            why = _agy_schema_refusal(_agy_schema(con), allowed, version)
            if why:
                return why
            con.execute("PRAGMA temp_store=MEMORY")  # why: the check sandbox has no /tmp; RLIMIT_AS bounds memory
            rows = con.execute("PRAGMA integrity_check").fetchall()
            if rows != [("ok",)]:
                return f"fails PRAGMA integrity_check: {str(rows[0][0] if rows else 'no result')[:120]}"
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            con.close()
    except AgyStateError as error:
        return str(error)
    except sqlite3.Error as error:
        return f"not a valid SQLite database: {error}"
    for suffix in ("-wal", "-shm"):
        side = path + suffix
        if os.path.exists(side):
            if suffix == "-wal" and os.path.getsize(side):
                return "its WAL could not be checkpointed"
            os.unlink(side)
    return None


# The db check runs in a child process under bwrap (_agy_check_db_sandboxed); these bound it.
AGY_CHECK_TIMEOUT = 120  # seconds of wall time before the child is killed
AGY_CHECK_LIMITS = {
    "RLIMIT_AS": 1 << 30,
    "RLIMIT_CPU": 60,
    "RLIMIT_FSIZE": 2 * AGY_BOX_MAX_BYTES,
    "RLIMIT_NOFILE": 64,
    "RLIMIT_CORE": 0,
}
_AGY_CHECK_OUTPUT_MAX = 1 << 16
_AGY_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
# The child imports this module from a read-only bind and runs _agy_check_child(src, out); nothing else.
_AGY_CHECK_CODE = "import sys; sys.path.insert(0, sys.argv[1]); import engines; sys.exit(engines._agy_check_child(sys.argv[2], sys.argv[3]))"


def _agy_check_prefix(src: str, out: str) -> tuple[list[str], str, str, str]:
    """bwrap argv for the db check child, and the paths it sees for src, out and this scripts dir.

    Every namespace is unshared (network included), so the child sees only /usr (with the /bin, /lib symlinks),
    the Python prefix and interpreter, /etc/ld.so.cache, this scripts dir and the snapshot dir `src`, all read-only;
    `out` (a fresh empty dir) is its only writable path: there is no /tmp, and the child keeps SQLite's temp storage
    in memory, under RLIMIT_AS. It dies with its parent, drops every capability and cannot make a user namespace of
    its own (--disable-userns, bwrap 0.8+; an older bwrap fails to start, which refuses the db). There is no seccomp
    filter. Raises AgyStateError when bwrap is not installed.
    """
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise AgyStateError("bubblewrap (bwrap) is not installed, so the db cannot be checked in a sandbox")
    cmd = [bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session"]
    cmd += ["--cap-drop", "ALL", "--clearenv"]
    cmd += ["--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", "/usr", "/usr"]
    for path in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        if os.path.islink(path):
            cmd += ["--symlink", os.readlink(path), path]
        elif os.path.isdir(path):
            cmd += ["--ro-bind", path, path]
    seen = set()
    # why: the interpreter file alone, never its directory (~/.local/bin, say, holds other files)
    for path in ("/etc/ld.so.cache", sys.base_prefix, sys.prefix, os.path.realpath(sys.executable)):
        real = os.path.realpath(path)
        if real in seen or real == os.sep or _is_under(real, "/usr") or not os.path.exists(real):
            continue
        seen.add(real)
        cmd += ["--ro-bind", real, real]
    cmd += ["--proc", "/proc", "--dev", "/dev"]
    cmd += ["--ro-bind", _AGY_SCRIPTS_DIR, "/delegate", "--ro-bind", src, "/in", "--bind", out, "/out", "--chdir", "/"]
    return cmd, "/in", "/out", "/delegate"


def _agy_check_child(src: str, out: str) -> int:
    """The sandboxed half of _agy_check_db_sandboxed: read the request on stdin, check a copy, print a verdict.

    The request is {"name", "allowed", "version"}; `name` and its -wal are copied from `src` into `out`, where
    _agy_check_db checks and checkpoints them. The verdict is one JSON object, {"refused": null} with `out` holding
    only the checkpointed db, or {"refused": "<why>"}.
    """
    import resource

    for limit, value in AGY_CHECK_LIMITS.items():
        resource.setrlimit(getattr(resource, limit), (value, value))
    request = json.loads(sys.stdin.read(_AGY_CHECK_OUTPUT_MAX << 4))
    name = request["name"]
    if not (name.endswith(".db") and AGY_CONVERSATION_ID.fullmatch(name[:-3])):
        raise ValueError(f"{name!r} is not a conversation db name")
    allowed = frozenset(tuple(row) for row in request["allowed"])
    for suffix in ("", "-wal"):
        if os.path.isfile(os.path.join(src, name + suffix)):
            shutil.copyfile(os.path.join(src, name + suffix), os.path.join(out, name + suffix))
    why = _agy_check_db(os.path.join(out, name), allowed, request["version"])
    print(json.dumps({"refused": why}), flush=True)
    return 0


def _agy_check_verdict(data: bytes) -> tuple[bool, str | None]:
    """(well_formed, refusal) from the child's output: exactly one JSON object {"refused": null | "<why>"}."""
    try:
        verdict = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, None
    if not isinstance(verdict, dict) or set(verdict) != {"refused"}:
        return False, None
    why = verdict["refused"]
    if why is not None and not isinstance(why, str):
        return False, None
    return True, why if why is None else why[:600]


def _agy_check_db_sandboxed(
    db_dir: str, name: str, allowed: frozenset = AGY_DB_SCHEMA, version: str | None = None
) -> str | None:
    """Why the db `name` in `db_dir` (a private snapshot) is refused, or None once it is replaced by the checked copy.

    why: _agy_check_db reads a file the sandbox wrote, so a db built to hit a SQLite parser bug must not reach the
    host's own SQLite. The whole check (schema match, integrity check, WAL checkpoint) runs in a child under bwrap
    (_agy_check_prefix, AGY_CHECK_LIMITS, AGY_CHECK_TIMEOUT). A crash, a hang, a non-zero exit, a malformed verdict,
    a missing bwrap or any unexpected output file refuses the db (fail closed). The checkpointed db the child wrote
    is the one installed: it is copied by fd over the snapshot db, its -wal removed, and on the host only its
    sqlite_schema is read again, immutable (no WAL, no lock), and must still match `allowed` byte for byte.
    """
    out = tempfile.mkdtemp(prefix="delegate-agy-dbcheck-", dir=os.path.dirname(os.path.abspath(db_dir)))
    try:
        try:
            prefix, src_in, out_in, scripts_in = _agy_check_prefix(db_dir, out)
        except AgyStateError as error:
            return str(error)
        argv = prefix + [os.path.realpath(sys.executable), "-I", "-S", "-B", "-c", _AGY_CHECK_CODE, scripts_in, src_in, out_in]
        request = json.dumps({"name": name, "allowed": [list(row) for row in allowed], "version": version}).encode()
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/", env={"PATH": "/usr/bin:/bin"}
            )
        except OSError as error:
            return f"the sandboxed db check could not start: {error.strerror or error}"
        try:
            data, timed_out = _agy_check_read(proc, request)
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
        if timed_out:
            return f"the sandboxed db check did not finish within {AGY_CHECK_TIMEOUT}s"
        if proc.returncode != 0 and len(data) <= _AGY_CHECK_OUTPUT_MAX:
            how = f"signal {-proc.returncode}" if proc.returncode < 0 else f"exit {proc.returncode}"
            return f"the sandboxed db check failed ({how})"
        ok, why = _agy_check_verdict(data) if len(data) <= _AGY_CHECK_OUTPUT_MAX else (False, None)
        if not ok:
            return "the sandboxed db check returned a malformed verdict"
        if why:
            return why
        try:
            return _agy_take_checked(out, db_dir, name, allowed, version)
        except (AgyStateError, OSError) as error:
            return f"the sandboxed db check output cannot be taken: {error}"
    finally:
        agy_box_remove(out)


def _agy_check_read(proc: subprocess.Popen, request: bytes) -> tuple[bytes, bool]:
    """Send `request`, then read the child's stdout until it closes, at most _AGY_CHECK_OUTPUT_MAX + 1 bytes (the
    child is killed past that) and AGY_CHECK_TIMEOUT seconds; return (data, timed_out). Nothing goes to disk."""
    import selectors

    deadline = time.monotonic() + AGY_CHECK_TIMEOUT
    pending = memoryview(request)
    os.set_blocking(proc.stdin.fileno(), False)
    data = b""
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        sel.register(proc.stdin, selectors.EVENT_WRITE)
        writing = True
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return data, True
            for key, _events in sel.select(left):
                if key.fileobj is proc.stdin:
                    try:
                        pending = pending[os.write(proc.stdin.fileno(), pending) :]
                    except BlockingIOError:
                        continue
                    except OSError:
                        pending = pending[:0]  # why: a child that died before reading is judged by its exit and output
                    if not pending:
                        sel.unregister(proc.stdin)
                        proc.stdin.close()
                        writing = False
                    continue
                chunk = os.read(proc.stdout.fileno(), 1 << 16)
                if not chunk:
                    if writing:
                        sel.unregister(proc.stdin)
                        proc.stdin.close()
                    break
                data += chunk
                if len(data) > _AGY_CHECK_OUTPUT_MAX:
                    proc.kill()
                    return data, False
            else:
                continue
            break
    try:
        proc.wait(timeout=max(deadline - time.monotonic(), 0.001))
    except subprocess.TimeoutExpired:
        return data, True
    return data, False


def _agy_take_checked(out: str, db_dir: str, name: str, allowed: frozenset, version: str | None) -> str | None:
    """Copy the child's checkpointed db from `out` over `name` in `db_dir` by fd, then re-read its schema."""
    out_fd = _agy_open_dir(out)
    dst_fd = _agy_open_dir(db_dir)
    try:
        if os.listdir(out_fd) != [name]:
            return "the sandboxed db check left unexpected files"
        try:
            src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=out_fd)
        except OSError as error:
            return f"the sandboxed db check output cannot be read: {_agy_open_error(out_fd, name, error)}"
        try:
            if not stat.S_ISREG(os.fstat(src).st_mode):
                return "the sandboxed db check output is not a regular file"
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(name + suffix, dir_fd=dst_fd)
                except FileNotFoundError:
                    pass
            _agy_copy_file(src, dst_fd, name, _AgyBudget(), f"conversations/{name}")
        finally:
            os.close(src)
    finally:
        os.close(out_fd)
        os.close(dst_fd)
    try:
        con = _agy_connect(os.path.join(db_dir, name), immutable=True)
        try:
            return _agy_schema_refusal(_agy_schema(con), allowed, version)
        finally:
            con.close()
    except sqlite3.Error as error:
        return f"not a valid SQLite database after the sandboxed check: {error}"


def _agy_open_state(home: str | None) -> int | None:
    """The host state dir, never through a symlink (AgyStateError); None when it does not exist."""
    path = agy_state_dir(home)
    try:
        return _agy_open_dir(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise AgyStateError(f"{path} is not a plain directory ({_agy_open_error(None, path, error)})") from error


def _agy_check_host_dirs(home: str | None) -> None:
    """Refuse, before a run, a host state dir, conversations/ or brain/ that is a symlink or not a directory."""
    state_fd = _agy_open_state(home)
    if state_fd is None:
        return
    try:
        for name in AGY_PRIVATE_DIRS:
            try:
                fd = _agy_subdir(state_fd, name)
            except OSError as error:
                raise AgyStateError(
                    f"{os.path.join(agy_state_dir(home), name)} is not a plain directory "
                    f"({_agy_open_error(state_fd, name, error)}); delegate never follows it"
                ) from error
            if fd is not None:
                os.close(fd)
    finally:
        os.close(state_fd)


def agy_runtime_dir(env: dict | None = None) -> str:
    """$XDG_RUNTIME_DIR, where boxes and stages live; AgyStateError without one.

    why: it is per-user (0700) and masked inside every sandbox; the temp dir is neither, so a run under /tmp
    could read another run's box or token stage.
    """
    env = os.environ if env is None else env
    runtime = env.get("XDG_RUNTIME_DIR")
    hint = "run it from a login session, or pass --no-sandbox"
    if not runtime or not os.path.isdir(runtime) or os.path.islink(runtime):
        raise AgyStateError(f"a sandboxed agy run needs $XDG_RUNTIME_DIR (a private per-user directory) for its private state; {hint}")
    st = os.lstat(runtime)
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise AgyStateError(
            f"$XDG_RUNTIME_DIR {runtime} must be owned by you with mode 0700 (it is "
            f"{oct(stat.S_IMODE(st.st_mode))}, uid {st.st_uid}): other users could read a run's box and token stage; {hint}"
        )
    # why: sandbox_prefix masks the dir with a tmpfs only under these conditions; unmasked, a run could read the
    # boxes and token stages of concurrent runs through the read-only /
    if os.path.realpath(runtime) == os.sep or _is_under("/run/systemd", runtime) or _is_under("/run/systemd", runtime, resolve=False):
        raise AgyStateError(f"$XDG_RUNTIME_DIR {runtime} covers / or /run/systemd, so the sandbox cannot mask it; {hint}")
    return runtime


def agy_runtime_overlaps(cwd: str, paths: list[str] | tuple = (), env: dict | None = None) -> list[str]:
    """The cwd (as ".") and scope paths that overlap $XDG_RUNTIME_DIR: there the sandbox would not mask it."""
    runtime = (os.environ if env is None else env).get("XDG_RUNTIME_DIR")
    if not runtime:
        return []
    bad = []
    for rel in [os.curdir, *paths]:
        full = os.path.join(os.path.abspath(cwd), rel)
        for resolve in (True, False):
            if _is_under(full, runtime, resolve) or _is_under(runtime, full, resolve):
                bad.append(rel)
                break
    return bad


def agy_version(
    agy: str,
    env: dict | None = None,
    timeout: float = 15,
    bwrap: str | None = None,
    cwd: str | None = None,
    home: str | None = None,
    mask_file: str | None = None,
) -> str | None:
    """The installed agy's version from `agy --version`, or None.

    With `bwrap` it runs inside the run's own sandbox prefix (read-only, $HOME masked, the state dir rebuilt
    without a box or stage) plus --unshare-net: the probe is meant for an unknown, newer agy. agy 1.6.1 answers
    offline and writes nothing.
    """
    run_env = dict(os.environ if env is None else env)
    run_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
    cmd = [agy, "--version"]
    if bwrap:
        extra = agy_state_layout(home) + ["--unshare-net"]
        prefix = sandbox_prefix(
            cwd or os.getcwd(), None, False, home=home, bwrap=bwrap, binary=agy, mask_file=mask_file, state_dirs=(), extra_args=extra
        )
        cmd = prefix + cmd
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=run_env).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"\d+\.\d+\.\d+\S*", out or "")
    return found.group(0) if found else None


def agy_version_drift(version: str | None) -> str | None:
    """Why a sandboxed run must not start with this agy, or None (the version AGY_DB_SCHEMA was pinned from)."""
    if version == AGY_DB_SCHEMA_VERSION:
        return None
    return (
        f"agy {version or '(unknown version)'} is installed, but the conversation db schema that sandboxed runs "
        f"accept (AGY_DB_SCHEMA) was pinned from agy {AGY_DB_SCHEMA_VERSION}; a newer agy may migrate it, and every "
        "copy-back would then be refused after the model round. Re-pin it: run one agy conversation yourself, then "
        "`python3 skills/delegate/scripts/agy_schema.py <its db>`, review the SQL of every added row, and paste the "
        f"output into engines.py (AGY_DB_SCHEMA and AGY_DB_SCHEMA_VERSION); or install agy {AGY_DB_SCHEMA_VERSION}, "
        "or pass --no-sandbox"
    )


def agy_box_open(home: str | None = None, env: dict | None = None, session: str | None = None) -> AgyBox:
    """A private 0700 box with empty `conversations/` and `brain/`, bound into the sandbox instead of the host dirs.

    Lives in $XDG_RUNTIME_DIR (agy_runtime_dir), like the stage. To resume `session`, its own files
    (conversations/<id>.db and -wal, the regular non-executable files of brain/<id>/) are copied in from the host by
    fd; anything else on the host stays where it is. Raises AgyStateError when the host state dir, conversations/
    or brain/ is a symlink, or the conversation is open in another agy process or changes while it is copied;
    the box is then removed.
    """
    runtime = agy_runtime_dir(env)
    _agy_check_host_dirs(home)
    path = tempfile.mkdtemp(prefix="delegate-agy-box-", dir=runtime)
    box = AgyBox(path, home)
    try:
        os.chmod(path, 0o700)
        for name in AGY_PRIVATE_DIRS:
            os.mkdir(os.path.join(path, name), 0o700)
        if session:
            _agy_stage_conversation(box, session)
    except BaseException:
        agy_box_remove(path)
        raise
    return box


def _agy_stage_conversation(box: AgyBox, conv: str) -> None:
    if not AGY_CONVERSATION_ID.fullmatch(conv):
        raise AgyStateError(f"{conv!r} is not an agy conversation id")
    box.session = conv
    state_fd = _agy_open_state(box.home)
    if state_fd is None:
        return
    conv_fd = box_fd = None
    try:
        conv_fd = _agy_subdir(state_fd, "conversations")
        if conv_fd is not None and _agy_in_use(conv_fd, conv):
            raise AgyStateError(
                f"conversation {conv} is open in another agy process (an interactive session or `agy server`); "
                "close it, or start a new conversation"
            )
        before = _agy_host_keys(conv_fd, conv)
        box_fd = _agy_open_dir(box.path)
        _agy_copy_conversation(state_fd, conv, box_fd, strict=False)
        if _agy_host_keys(conv_fd, conv) != before:
            raise AgyStateError(f"conversation {conv} changed on the host while it was copied; try again")
        box.host[conv] = before
        box.schemas[conv], box.host_extra = _agy_staged_schema(box.path, conv)
    except OSError as error:
        raise AgyStateError(f"could not stage conversation {conv}: {error}") from error
    finally:
        for fd in (conv_fd, box_fd, state_fd):
            if fd is not None:
                os.close(fd)


def _agy_staged_schema(box_path: str, conv: str) -> tuple[frozenset, list[str]]:
    """The schema of the host copy just staged and its rows outside AGY_DB_SCHEMA, read from a private copy.

    Read the same way as at copy-back (sqlite_schema first, nothing else). A host row outside the pinned set is
    allowed for this resume only because it was already on the host (the user's own data), and is returned to be
    reported; a trigger, view, virtual table or non-canonical row (_agy_schema_problems) refuses the resume.
    """
    src = os.path.join(box_path, "conversations", conv + ".db")
    if not os.path.isfile(src):
        return frozenset(), []
    tmp = tempfile.mkdtemp(prefix="delegate-agy-schema-", dir=os.path.dirname(box_path))
    try:
        for suffix in ("", "-wal"):
            if os.path.isfile(src + suffix):
                shutil.copyfile(src + suffix, os.path.join(tmp, conv + ".db" + suffix))
        try:
            con = _agy_connect(os.path.join(tmp, conv + ".db"))
            try:
                full = list(con.execute("SELECT type, name, tbl_name, sql, rootpage FROM sqlite_schema"))
            finally:
                con.close()
        except sqlite3.Error as error:
            raise AgyStateError(f"the host copy of agy conversation {conv} is not a valid SQLite database: {error}") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    rows = frozenset(tuple(r[:4]) for r in full)
    extra = [r for r in full if tuple(r[:4]) not in AGY_DB_SCHEMA]
    bad = _agy_schema_problems(extra)
    if bad:
        raise AgyStateError(
            f"the host copy of agy conversation {conv} has schema rows that run SQL or are not plain tables and "
            f"indexes: {', '.join(bad)[:300]}; review that db before resuming it"
        )
    return rows, [f"{kind} {name}" for kind, name, *_ in extra]


def _agy_chmod_dir(dir_fd: int, name: str) -> int | None:
    """chmod 0700 the directory `name` without following a symlink; return an fd to list it, or None."""
    try:
        handle = os.open(name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        # why: fchmod refuses an O_PATH fd; its /proc magic link names exactly that directory, never a symlink
        os.chmod(f"/proc/self/fd/{handle}", 0o700)
        return os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=handle)
    except OSError:
        return None
    finally:
        os.close(handle)


def _agy_box_empty(path: str) -> None:
    """Empty the box at `path` depth-first, with a fixed number of fds open however deep or wide the tree is.

    Each directory is reached through an O_PATH fd opened from its parent's fd with O_NOFOLLOW and given owner rwx
    back (_agy_chmod_dir) before it is listed; only the current directory's fd stays open, the chain above it is
    kept as names and (st_dev, st_ino) keys, and the walk climbs back through "..", checked against the key.
    """
    parent = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        cur = _agy_chmod_dir(parent, os.path.basename(path))
    finally:
        os.close(parent)
    if cur is None:
        return
    frames: list[tuple[str, tuple[int, int], list[str]]] = []
    pending: list[str] | None = None
    try:
        while True:
            if pending is None:
                pending = []
                for name in os.listdir(cur):
                    try:
                        st = os.lstat(name, dir_fd=cur)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        pending.append(name)
                    else:
                        os.unlink(name, dir_fd=cur)
            if pending:
                name = pending.pop()
                child = _agy_chmod_dir(cur, name)
                if child is None:
                    continue
                st = os.fstat(cur)
                frames.append((name, (st.st_dev, st.st_ino), pending))
                os.close(cur)
                cur, pending = child, None
                continue
            if not frames:
                return
            name, key, pending = frames.pop()
            up = os.open("..", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=cur)
            os.close(cur)
            cur = up
            st = os.fstat(cur)
            if (st.st_dev, st.st_ino) != key:
                raise OSError(errno.ESTALE, "the box changed during its removal")
            try:
                os.rmdir(name, dir_fd=cur)
            except OSError:
                pass
    finally:
        os.close(cur)


def agy_box_remove(path: str | None) -> bool:
    """Remove a box, first giving the owner rwx back on every directory a run chmod-ed (0000, 0111, 0555) in it.

    Never raises: True once the box is gone (or there was none), False when some of it stays in $XDG_RUNTIME_DIR,
    private like a killed run's box, where nothing loads it. No symlink is followed, any depth is handled, and the
    open fds stay fixed (_agy_box_empty). why: shutil.rmtree cannot list or empty a 0000 or 0555 directory, and a
    walk holding one fd per level runs out of fds on a chain a run built with `mkdir -p`.
    """
    if not path:
        return True
    path = os.path.abspath(path)
    try:
        _agy_box_empty(path)
    except (OSError, ValueError):
        pass
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:  # noqa: BLE001 - why: an old recursive rmtree can hit RecursionError on a deep leftover
        pass
    return not os.path.lexists(path)


def _agy_snapshot(box: AgyBox, dest: str) -> list[str]:
    """Copy the run's own conversation from the box into `dest` and validate it; return the problems found."""
    conv = box.session
    if not conv:
        return []
    if not AGY_CONVERSATION_ID.fullmatch(conv):
        return [f"conversation id {conv!r} (not an agy conversation id)"]
    box_fd = _agy_open_dir(box.path)
    dest_fd = _agy_open_dir(dest)
    try:
        problems = _agy_copy_conversation(box_fd, conv, dest_fd, strict=True)
    except (AgyStateError, OSError) as error:
        return [str(error)]
    finally:
        os.close(box_fd)
        os.close(dest_fd)
    db = os.path.join(dest, "conversations", conv + ".db")
    if os.path.exists(db):
        why = _agy_check_db_sandboxed(
            os.path.dirname(db), conv + ".db", AGY_DB_SCHEMA | box.schemas.get(conv, frozenset()), box.agy_version
        )
        if why:
            problems.append(f"conversations/{conv}.db ({why})")
    elif os.path.exists(db + "-wal"):
        problems.append(f"conversations/{conv}.db-wal (a WAL without its database)")
    return sorted(problems)


def agy_box_problems(box: AgyBox | None) -> list[str]:
    """What in the run's own conversation would be refused at copy-back (checked on a private copy)."""
    if box is None or not box.session:
        return []
    left = agy_host_leftovers(box)
    if left:
        return left
    dest = tempfile.mkdtemp(prefix="delegate-agy-check-", dir=os.path.dirname(box.path))
    try:
        return _agy_snapshot(box, dest)
    finally:
        shutil.rmtree(dest, ignore_errors=True)


class _AgyInstallError(OSError):
    """An install step failed; `label` is the brain/<id>/... or conversations/... path it was writing."""

    def __init__(self, label: str, error: OSError):
        super().__init__(error.errno, error.strerror)
        self.label = label


def _agy_write_temp(src_dir_fd: int, name: str, dst_dir_fd: int) -> str:
    """Write `name` from `src_dir_fd` into `dst_dir_fd` under a fresh O_CREAT | O_EXCL name; return that name."""
    tmp = f".{name}.delegate-{os.getpid()}-{time.time_ns()}"
    src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=src_dir_fd)
    try:
        dst = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dst_dir_fd)
        try:
            with os.fdopen(src, "rb", closefd=False) as fin, os.fdopen(dst, "wb", closefd=False) as fout:
                shutil.copyfileobj(fin, fout)
            os.fsync(dst)
        except BaseException:
            os.close(dst)
            os.unlink(tmp, dir_fd=dst_dir_fd)
            raise
        os.close(dst)
    finally:
        os.close(src)
    return tmp


def _agy_put(src_dir_fd: int, name: str, dst_dir_fd: int) -> None:
    """Write `name` under an O_EXCL temp name, then rename it over `name` (a symlink there is replaced, never followed)."""
    tmp = _agy_write_temp(src_dir_fd, name, dst_dir_fd)
    try:
        os.rename(tmp, name, src_dir_fd=dst_dir_fd, dst_dir_fd=dst_dir_fd)
    except BaseException:
        os.unlink(tmp, dir_fd=dst_dir_fd)
        raise


def _agy_host_dir_writable(st: os.stat_result) -> bool:
    return st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) & 0o300 == 0o300


def _agy_host_tree_problems(snap_fd: int, host_fd: int | None, label: str) -> list[str]:
    """Paths of the host brain/<id>/ tree the snapshot would write through or over that are not plain, writable
    dirs and files; an unreadable host dir is named too. Nothing is written; every fd opened here is closed."""
    problems: list[str] = []
    if host_fd is not None and not _agy_host_dir_writable(os.fstat(host_fd)):
        return [f"{label} (on the host: not writable)"]
    stack = [(os.dup(snap_fd), None if host_fd is None else os.dup(host_fd), label)]
    try:
        while stack:
            sfd, hfd, where = stack.pop()
            try:
                for name in sorted(os.listdir(sfd)):
                    path = f"{where}/{name}"
                    is_dir = stat.S_ISDIR(os.lstat(name, dir_fd=sfd).st_mode)
                    try:
                        host = os.lstat(name, dir_fd=hfd) if hfd is not None else None
                    except FileNotFoundError:
                        host = None
                    if host is not None and (
                        stat.S_ISLNK(host.st_mode) and is_dir
                        or (stat.S_ISDIR(host.st_mode) != is_dir and not stat.S_ISLNK(host.st_mode))
                    ):
                        problems.append(f"{path} (on the host: {'a symlink' if stat.S_ISLNK(host.st_mode) else 'another file type'})")
                        continue
                    if not is_dir:
                        continue
                    if host is not None and not _agy_host_dir_writable(host):
                        problems.append(f"{path} (on the host: not writable)")
                        continue
                    child_s = _agy_open_dir(name, sfd)
                    try:
                        child_h = _agy_open_dir(name, hfd) if host is not None else None
                    except OSError as error:
                        os.close(child_s)
                        problems.append(f"{path} (on the host: {_agy_open_error(hfd, name, error)})")
                        continue
                    stack.append((child_s, child_h, path))
            except OSError as error:
                problems.append(f"{where} (on the host: {error.strerror or error})")
            finally:
                os.close(sfd)
                if hfd is not None:
                    os.close(hfd)
    finally:
        for sfd, hfd, _where in stack:
            os.close(sfd)
            if hfd is not None:
                os.close(hfd)
    return problems


def _agy_put_tree(src_fd: int, dst_fd: int, label: str, copied: list[str]) -> None:
    for name in sorted(os.listdir(src_fd)):
        path = f"{label}/{name}"
        try:
            if stat.S_ISDIR(os.lstat(name, dir_fd=src_fd).st_mode):
                child = _agy_open_dir(name, src_fd)
                try:
                    out = _agy_dest_dir(dst_fd, [name])
                    try:
                        _agy_put_tree(child, out, path, copied)
                    finally:
                        os.close(out)
                finally:
                    os.close(child)
            else:
                _agy_put(src_fd, name, dst_fd)
                copied.append(path)
        except _AgyInstallError:
            raise
        except OSError as error:
            raise _AgyInstallError(path, error) from error


_AGY_SETTLE = 0.05  # seconds a host open that raced the rename gets to reach its fd table before the last scan


def _agy_lock(fd: int) -> None:
    """An open file description write lock on the whole file (F_OFD_SETLK): BlockingIOError or PermissionError when
    another process holds any POSIX lock on it. why: OFD locks, unlike classic POSIX ones, survive this process
    closing another fd to the same file, and conflict with the classic locks SQLite takes."""
    fcntl.fcntl(fd, fcntl.F_OFD_SETLK, struct.pack(_AGY_FLOCK, fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0))


def _agy_hold(conv_fd: int, conv: str) -> tuple[dict[str, int] | None, str]:
    """Write-lock the host db, -wal and -shm that exist (by fd, whole file); (fds, "") or (None, why not).

    SQLite takes a lock on the db before it reads it or opens its WAL, and every open connection in WAL mode holds
    one on the -shm, so while these are held no connection is open and none can start. A symlink, a non-regular file
    or one this process cannot open read-write is never replaced either, and named as such. The caller closes the
    fds, which releases the locks.
    """
    held: dict[str, int] = {}
    why = ""
    try:
        for suffix in (".db", ".db-wal", ".db-shm"):
            try:
                fd = os.open(conv + suffix, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=conv_fd)
            except FileNotFoundError:
                continue
            except OSError as error:
                why = f"{conv}{suffix} on the host: {_agy_open_error(conv_fd, conv + suffix, error)}"
                raise
            held[suffix] = fd
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                why = f"{conv}{suffix} on the host: not a regular file"
                raise OSError(errno.EINVAL, why)
            try:
                _agy_lock(fd)
            except OSError:
                why = "open in another agy process, an interactive session or `agy server`"
                raise
    except OSError:
        for fd in held.values():
            os.close(fd)
        return None, why
    return held, ""


def _agy_proc_problem() -> str | None:
    """Why /proc cannot show every process that may hold the host db open, or None.

    A /proc that cannot be read, or delegate in a nested PID namespace (more than one NSpid field: processes outside
    it are not listed), cannot prove the db closed.
    """
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            nspid = next((line.split()[1:] for line in fh if line.startswith("NSpid:")), [])
        os.listdir("/proc")
    except OSError:
        return "cannot tell whether another process has it open: /proc is not readable"
    if len(nspid) > 1:
        return "cannot tell whether another process has it open: delegate runs in a nested PID namespace"
    return None


def _agy_fdinfo_key(path: str) -> tuple[str, str] | None:
    """(mnt_id, ino) of an open fd from its /proc fdinfo, which procfs fills in without asking the file's filesystem."""
    try:
        with open(path, encoding="ascii", errors="replace") as fh:
            fields = dict(line.split(":", 1) for line in fh.read(4096).splitlines() if ":" in line)
    except OSError:
        return None
    mnt, ino = fields.get("mnt_id", "").strip(), fields.get("ino", "").strip()
    return (mnt, ino) if mnt and ino else None


def _agy_openers(fds: list[int], conv: str) -> tuple[list[int] | None, str]:
    """(pids of other processes holding any of the files of `fds` open, "") or (None, why that cannot be told).

    why: an idle connection in rollback-journal mode, or a host agy that opened the db and now waits on a lock,
    holds no lock; only its fd shows it. Linux /proc only, and no getattr on another process's fd unless it is
    already a likely match, so an fd on a hung FUSE mount cannot stall the scan while the locks are held: an fd
    matches when its fdinfo mount id and inode equal one of `fds` (so any other hard-link name of the db is seen
    too), or, on a kernel whose fdinfo has no inode, when its link names this conversation's files and its device and
    inode match. See _agy_proc_problem for when nothing can be told.
    """
    keys = {(st.st_dev, st.st_ino) for st in map(os.fstat, fds)}
    if not keys:
        return [], ""
    why = _agy_proc_problem()
    if why:
        return None, why
    own = {_agy_fdinfo_key(f"/proc/self/fdinfo/{fd}") for fd in fds}
    by_info = None not in own
    try:
        pids = [int(p) for p in os.listdir("/proc") if p.isdigit() and int(p) != os.getpid()]
    except OSError:
        return None, "cannot tell whether another process has it open: /proc is not readable"
    found: list[int] = []
    for pid in pids:
        try:
            names = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue  # gone, or another user's (which cannot open the user's 0700 state dir)
        for name in names:
            if by_info:
                if _agy_fdinfo_key(f"/proc/{pid}/fdinfo/{name}") in own:
                    found.append(pid)
                    break
                continue
            link = f"/proc/{pid}/fd/{name}"
            try:
                target = os.readlink(link)
            except OSError:
                continue
            if not os.path.basename(target.removesuffix(" (deleted)")).startswith((conv, "." + conv)):
                continue
            try:
                st = os.stat(link)
            except OSError:
                continue
            if (st.st_dev, st.st_ino) in keys:
                found.append(pid)
                break
    return found, ""


def _agy_openers_text(openers: list[int] | None, why: str) -> str:
    return why if openers is None else f"open in another process, pid {', '.join(map(str, openers))}"


AGY_BACKUP = re.compile(r"\.(?P<conv>[0-9a-f-]{36})(?P<suffix>\.db(?:-wal|-shm)?)\.delegate-old-(?P<pid>\d+)-(?P<ns>\d+)")
AGY_INSTALL_TMP = re.compile(r"\.(?P<conv>[0-9a-f-]{36})\.db\.delegate-(?P<pid>\d+)-(?P<ns>\d+)")


AGY_LEFTOVER_NOTE = "left by an earlier delegate copy-back; inspect and remove by hand"


def _agy_leftovers(conv_fd: int, conv: str) -> list[str]:
    """Problems naming every backup or temp name a delegate copy-back left for `conv` in conversations/.

    Read-only: nothing is renamed or removed, whatever pid made it. why: such a name may hold the only copy of host
    commits (a failed restore, a host write after the stamp, a kill between unlinking the -wal and the rename), and
    neither its pid (reused, or from another PID namespace) nor its times prove it redundant.
    """
    names = sorted(
        name
        for name in os.listdir(conv_fd)
        for match in [AGY_BACKUP.fullmatch(name) or AGY_INSTALL_TMP.fullmatch(name)]
        if match and match["conv"] == conv
    )
    return [f"conversations/{name} ({AGY_LEFTOVER_NOTE})" for name in names]


def agy_host_leftovers(box: AgyBox | None) -> list[str]:
    """_agy_leftovers() for the run's own conversation in the host state dir; [] when there is none to check."""
    if box is None or not box.session or not AGY_CONVERSATION_ID.fullmatch(box.session):
        return []
    try:
        state_fd = _agy_open_state(box.home)
    except AgyStateError as error:
        return [str(error)]
    if state_fd is None:
        return []
    try:
        conv_fd = _agy_subdir(state_fd, "conversations")
        if conv_fd is None:
            return []
        try:
            return _agy_leftovers(conv_fd, box.session)
        finally:
            os.close(conv_fd)
    except OSError as error:
        return [f"conversations (on the host: {error.strerror or error})"]
    finally:
        os.close(state_fd)


def _agy_same_file(dir_fd: int, a: str, b: str) -> bool:
    try:
        sa, sb = os.lstat(a, dir_fd=dir_fd), os.lstat(b, dir_fd=dir_fd)
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _remove_quietly_at(dir_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


def _agy_restore(conv_fd: int, conv: str, backups: dict[str, str]) -> list[str]:
    """Rename the backups back, db first, stopping at the first failure; return the backups still in place.

    why: an old -wal restored beside any db but the old one would be replayed onto it, so nothing after a failed
    step is restored, and a backup that is not back under its name is never removed.
    """
    order = [s for s in (".db", ".db-wal", ".db-shm") if s in backups]
    for i, suffix in enumerate(order):
        try:
            if _agy_same_file(conv_fd, backups[suffix], conv + suffix):
                # why: rename(2) between two names of one inode succeeds and changes nothing; the backup must go
                os.unlink(backups[suffix], dir_fd=conv_fd)
            else:
                os.rename(backups[suffix], conv + suffix, src_dir_fd=conv_fd, dst_dir_fd=conv_fd)
        except OSError as error:
            return [
                f"conversations/{backups[s]} (the host {conv}{s}, not restored"
                + (f": {error.strerror or error}" if s == suffix else "")
                + ")"
                for s in order[i:]
            ]
        del backups[suffix]
    return []


def _agy_swap_db(
    snap_conv: int, conv: str, conv_fd: int, held: dict[str, int], fds: list[int]
) -> tuple[str | None, list[str], bool]:
    """Rename the snapshot db over the host one while `held` keeps its old files locked; return (kept, failed,
    installed), installed being True when the run's db is under the real name.

    The new db is written under an O_EXCL temp name and locked before it gets the real name. The old db, -wal and -shm
    get hard-linked backup names first; the old -wal and -shm are removed (a stale WAL would be replayed onto the new
    db), the new db is renamed into place, and once a host open racing the rename has had _AGY_SETTLE to land, /proc
    is scanned for any other process holding an old file open. One that did would go on writing into the old,
    unlinked db once the locks are released, so the old files are renamed back (_agy_restore, db first) and the run's
    copy is discarded: `kept` says why. A restore that stops partway, or an install error, is in `failed`, which
    names every backup left in place; a backup is removed only once it is back under its name or superseded. With no
    host db, the new one is linked in only if none appeared meanwhile.
    """
    tmp = _agy_write_temp(snap_conv, conv + ".db", conv_fd)
    backups: dict[str, str] = {}
    swapped = installed = False
    try:
        new_fd = os.open(tmp, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=conv_fd)
        fds.append(new_fd)
        _agy_lock(new_fd)
        if ".db" not in held:
            try:
                os.link(tmp, conv + ".db", src_dir_fd=conv_fd, dst_dir_fd=conv_fd, follow_symlinks=False)
            except FileExistsError:
                return "appeared on the host during the copy-back", [], False
            return None, [], True
        stamp = f"delegate-old-{os.getpid()}-{time.time_ns()}"
        for suffix, fd in held.items():
            name = f".{conv}{suffix}.{stamp}"
            os.link(conv + suffix, name, src_dir_fd=conv_fd, dst_dir_fd=conv_fd, follow_symlinks=False)
            backups[suffix] = name
            linked, old = os.lstat(name, dir_fd=conv_fd), os.fstat(fd)
            if (linked.st_dev, linked.st_ino) != (old.st_dev, old.st_ino):
                raise OSError(errno.ESTALE, f"{conv}{suffix} was replaced on the host during the copy-back")
        swapped = True
        for suffix in (".db-wal", ".db-shm"):
            try:
                os.unlink(conv + suffix, dir_fd=conv_fd)
            except FileNotFoundError:
                pass
        os.rename(tmp, conv + ".db", src_dir_fd=conv_fd, dst_dir_fd=conv_fd)
        installed = True
        time.sleep(_AGY_SETTLE)
        openers, why = _agy_openers(list(held.values()), conv)
        if openers is None or openers:
            left = _agy_restore(conv_fd, conv, backups)
            text = f"{_agy_openers_text(openers, why)} during the copy-back"
            if left:
                return None, [f"conversations/{conv}.db ({text}; restoring the host copy failed, so the run's db is in place)"] + left, ".db" in backups
            return f"{text}: the host copy was restored", [], False
        swapped = False  # why: installed; the backups are superseded
        return None, [], True
    except OSError as error:
        if not swapped:
            raise
        left = _agy_restore(conv_fd, conv, backups)
        note = "the host copy was restored" if not left else "restoring the host copy failed"
        return None, [f"conversations/{conv}.db ({error.strerror or error}; {note})"] + left, installed and ".db" in backups
    finally:
        _remove_quietly_at(conv_fd, tmp)
        if not swapped:
            for name in backups.values():
                _remove_quietly_at(conv_fd, name)


def _agy_install(box: AgyBox, snap: str) -> AgyCopyBack:
    """Copy the validated snapshot of the run's conversation into the host state dir, by fd only.

    Every host path the copy would write through or over is checked first (a symlink or a changed file type
    refuses the copy-back before any write). brain/<id>/ goes first and the db last: the new db is written under
    an O_EXCL temp name, the old -wal and -shm are removed only then, and the rename comes last, so a failure
    never leaves the old db without its WAL. An install error after a write names what was already copied.
    """
    conv = box.session
    # why: first, so a /proc that cannot show every process is known before anything on the host is read or written
    why = _agy_proc_problem()
    if why:
        return AgyCopyBack(kept=[f"conversations/{conv}.db ({why})"])
    try:
        state_fd = _agy_open_state(box.home)
    except AgyStateError as error:
        return AgyCopyBack(refused=[str(error)])
    if state_fd is None:
        return AgyCopyBack(refused=[f"{agy_state_dir(box.home)} (missing)"])
    copied: list[str] = []
    fds: list[int] = [state_fd]
    step, writing = "conversations", False
    try:
        snap_fd = _agy_open_dir(snap)
        fds.append(snap_fd)
        snap_conv = _agy_subdir(snap_fd, "conversations")
        snap_brain = _agy_subdir(snap_fd, "brain")
        fds += [fd for fd in (snap_conv, snap_brain) if fd is not None]
        has_db = snap_conv is not None and os.path.exists(os.path.join(snap, "conversations", conv + ".db"))
        has_brain = snap_brain is not None and os.path.isdir(os.path.join(snap, "brain", conv))
        if not has_db and not has_brain:
            return AgyCopyBack()
        for step in AGY_PRIVATE_DIRS:
            try:
                fd = _agy_subdir(state_fd, step, create=True)
            except OSError as error:
                return AgyCopyBack(refused=[f"{step} (on the host: {_agy_open_error(state_fd, step, error)})"])
            fds.append(fd)
            if not _agy_host_dir_writable(os.fstat(fd)):
                return AgyCopyBack(refused=[f"{step} (on the host: not writable)"])
        conv_fd, brain_fd = fds[-2], fds[-1]
        step = f"conversations/{conv}.db"
        if has_db and stat.S_ISDIR((_agy_lstat_key(conv_fd, conv + ".db") or [0, 0])[1]):
            return AgyCopyBack(refused=[f"conversations/{conv}.db (on the host: a directory)"])
        # why: held from the in-use check to the rename, so no SQLite connection can start on the host copy meanwhile
        held, why = _agy_hold(conv_fd, conv)
        if held is None:
            return AgyCopyBack(kept=[f"conversations/{conv}.db ({why})"])
        fds += held.values()
        left = _agy_leftovers(conv_fd, conv)
        if left:
            return AgyCopyBack(refused=left)
        if _agy_host_keys(conv_fd, conv) != box.host.get(conv, dict.fromkeys(AGY_DB_SUFFIXES)):
            return AgyCopyBack(kept=[f"conversations/{conv}.db (changed on the host during the run)"])
        openers, why = _agy_openers(list(held.values()), conv)
        if openers is None or openers:
            return AgyCopyBack(kept=[f"conversations/{conv}.db ({_agy_openers_text(openers, why)})"])
        if has_brain:
            step = f"brain/{conv}"
            host_tree = None
            try:
                host_tree = _agy_open_dir(conv, brain_fd)
            except FileNotFoundError:
                pass
            except OSError as error:
                return AgyCopyBack(refused=[f"brain/{conv} (on the host: {_agy_open_error(brain_fd, conv, error)})"])
            src = _agy_open_dir(conv, snap_brain)
            fds.append(src)
            try:
                problems = _agy_host_tree_problems(src, host_tree, f"brain/{conv}")
            finally:
                if host_tree is not None:
                    os.close(host_tree)
            if problems:
                return AgyCopyBack(refused=problems)
            writing = True
            dst = _agy_dest_dir(brain_fd, [conv])
            fds.append(dst)
            _agy_put_tree(src, dst, f"brain/{conv}", copied)
        if has_db:
            step, writing = f"conversations/{conv}.db", True
            why, failed, installed = _agy_swap_db(snap_conv, conv, conv_fd, held, fds)
            if failed:
                if installed:
                    copied.append(f"conversations/{conv}.db")
                return AgyCopyBack(copied=copied, failed=failed)
            if why:
                return AgyCopyBack(copied=copied, kept=[f"conversations/{conv}.db ({why})"])
            copied.append(f"conversations/{conv}.db")
    except _AgyInstallError as error:
        return AgyCopyBack(copied=copied, failed=[f"{error.label} ({error.strerror})"])
    except OSError as error:
        if not writing:
            return AgyCopyBack(refused=[f"{step} (on the host: {error.strerror or error})"])
        return AgyCopyBack(copied=copied, failed=[f"{step} ({error.strerror or error})"])
    finally:
        for fd in reversed(fds):
            os.close(fd)
    return AgyCopyBack(copied=copied)


def agy_copy_back(box: AgyBox | None) -> AgyCopyBack:
    """Copy the run's own conversation (box.session) from its box to the host; return an AgyCopyBack.

    Only conversations/<id>.db (its WAL checkpointed into it) and the regular files of brain/<id>/ leave the box.
    Each is first copied by fd into a private snapshot and validated: the db must pass `PRAGMA integrity_check`
    and hold only AGY_DB_SCHEMA rows (or those of the host copy it resumed), and brain/<id>/ may hold only
    directories and regular, non-executable files with no AGY_RW_DENY_NAMES or *.so name. Any problem refuses the
    whole copy-back (`refused`). On the host each file is written under an O_EXCL name and renamed into place
    through directory fds opened without following symlinks; nothing else on the host is touched, and a
    conversation another agy process holds open or changed during the run is never overwritten: it is named in
    `kept` and the run's copy is discarded. An install error after a write is in `failed`, with `copied` naming
    what was already written.
    """
    if box is None or not box.session:
        return AgyCopyBack()
    left = agy_host_leftovers(box)
    if left:
        return AgyCopyBack(refused=left)
    snap = tempfile.mkdtemp(prefix="delegate-agy-check-", dir=os.path.dirname(box.path))
    try:
        problems = _agy_snapshot(box, snap)
        if problems:
            return AgyCopyBack(refused=problems)
        return _agy_install(box, snap)
    finally:
        shutil.rmtree(snap, ignore_errors=True)


# Delegate's own agy bookkeeping, outside every directory the sandbox can write and every one agy loads.
AGY_DELEGATE_STATE = ".local/state/delegate-agy"


def agy_delegate_dir(home: str | None = None, name: str = "") -> str:
    return os.path.join(os.path.abspath(home or os.path.expanduser("~")), AGY_DELEGATE_STATE, name)


def _agy_suspect(entry: str, st: os.stat_result) -> bool:
    mode = st.st_mode
    if stat.S_ISDIR(mode):
        return False
    return bool(
        stat.S_ISLNK(mode)
        or not stat.S_ISREG(mode)
        or mode & 0o111
        or entry in AGY_RW_DENY_NAMES
        or entry.endswith(AGY_RW_DENY_SUFFIXES)
    )


def _agy_key(st: os.stat_result, entry: str, dir_fd: int) -> list:
    # why: ctime cannot be set from user space, so a rewrite in place never keeps the key of the original
    key: list = [st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
    if stat.S_ISLNK(st.st_mode):
        # why: a symlink recreated with a new target can reuse the inode within one coarse ctime tick
        key.append(os.readlink(entry, dir_fd=dir_fd))
    return key


def agy_suspects(home: str | None = None) -> dict[str, list]:
    """Every entry in the writable state dirs that host agy could load or follow, mapped to its identity key.

    Suspect: symlinks, device files, FIFOs and sockets, files with any exec bit, and files named like config or
    code host agy loads (AGY_RW_DENY_NAMES, *.so). Regular data files of any other name are agy's own.
    """
    state = agy_state_dir(home)
    found: dict[str, list] = {}
    for name in AGY_RW_DIRS:
        root = os.path.join(state, name)
        if os.path.islink(root) or not os.path.isdir(root):
            continue
        # why: fwalk opens each directory through its parent's fd and never descends into a symlink, even one
        # swapped in for a directory during the walk, so the scan never leaves the state dir
        for dirpath, dirnames, filenames, dirfd in os.fwalk(root, follow_symlinks=False):
            for entry in dirnames + filenames:
                try:
                    st = os.lstat(entry, dir_fd=dirfd)
                    if _agy_suspect(entry, st):
                        found[os.path.join(dirpath, entry)] = _agy_key(st, entry, dirfd)
                except OSError:
                    continue  # why: host agy renames and removes files here while the run is scanned
    return found


def agy_find_persisted(home: str | None = None, baseline: dict | None = None) -> list[str]:
    """Suspect entries that are not in `baseline` unchanged at the same path; with no baseline, every suspect."""
    baseline = baseline or {}
    return sorted(path for path, key in agy_suspects(home).items() if baseline.get(path) != key)


def _agy_private_dirs(path: str, home: str | None = None) -> None:
    """Create `path` and every missing level below ~/.local/state with mode 0700, whatever the umask."""
    root = agy_delegate_dir(home)
    os.makedirs(os.path.dirname(root.rstrip(os.sep)), exist_ok=True)
    levels = []
    current = os.path.abspath(path)
    while current != os.path.dirname(root.rstrip(os.sep)) and not os.path.isdir(current):
        levels.append(current)
        current = os.path.dirname(current)
    for level in reversed(levels):
        try:
            os.mkdir(level, 0o700)
        except FileExistsError:
            continue
        os.chmod(level, 0o700)


def _agy_open_dir(path: str, dir_fd: int | None = None) -> int:
    """An fd for the directory `path` (relative to `dir_fd`), failing if its last component is a symlink."""
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)


def _agy_open_parent(state_fd: int, rel: str) -> tuple[int, str]:
    """Open the parent of `rel` (relative to agy's state dir) one level at a time without following symlinks.

    Returns (parent fd, entry name). `rel` must lie inside one of AGY_RW_DIRS; a parent that is a symlink or
    gone raises OSError, so nothing outside the state dir is ever reached through it.
    """
    parts = rel.split(os.sep)
    if len(parts) < 2 or parts[0] not in AGY_RW_DIRS or any(p in ("", os.curdir, os.pardir) for p in parts):
        raise OSError(errno.EINVAL, "not inside a writable agy state dir", rel)
    fd = os.dup(state_fd)
    try:
        for part in parts[:-1]:
            child = _agy_open_dir(part, fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd, parts[-1]


def _agy_dest_dir(root_fd: int, parts: list[str]) -> int:
    """Create (mode 0700) and open each level of `parts` below `root_fd` without following symlinks.

    A symlink at any level, such as one an earlier pass quarantined, raises OSError (ELOOP), so a move never
    lands outside the quarantine tree.
    """
    fd = os.dup(root_fd)
    try:
        for part in parts:
            if part in ("", os.curdir, os.pardir):
                raise OSError(errno.EINVAL, "bad quarantine path component", part)
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
                created = True
            except FileExistsError:
                created = False
            child = _agy_open_dir(part, fd)
            os.close(fd)
            fd = child
            if created:
                os.fchmod(fd, 0o700)  # why: whatever the umask
    except BaseException:
        os.close(fd)
        raise
    return fd


def _agy_free_name(dir_fd: int, name: str) -> str:
    """`name`, or `name.<n>` for the first n not taken in `dir_fd`: a re-planted entry never replaces a copy."""
    candidate, n = name, 0
    while True:
        try:
            os.lstat(candidate, dir_fd=dir_fd)
        except FileNotFoundError:
            return candidate
        n += 1
        candidate = f"{name}.{n}"


class _AgyCopiedError(OSError):
    """The cross-filesystem copy finished, but the source could not be deleted."""


def _agy_move(src_fd: int, name: str, dst_fd: int, dest: str) -> None:
    """Rename `name` in `src_fd` to `dest` in `dst_fd`; across filesystems copy it (symlinks as links, mode
    and mtime kept, links never followed), then delete it."""
    try:
        os.rename(name, dest, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    st = os.lstat(name, dir_fd=src_fd)
    if stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(name, dir_fd=src_fd), dest, dir_fd=dst_fd)
    elif stat.S_ISREG(st.st_mode):
        src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=src_fd)
        try:
            # why: the entry may have been swapped for a FIFO or device since the lstat; never read one
            if not stat.S_ISREG(os.fstat(src).st_mode):
                raise OSError(errno.EXDEV, "cannot copy a special file across filesystems", name)
            dst = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dst_fd)
            try:
                with os.fdopen(src, "rb", closefd=False) as fin, os.fdopen(dst, "wb", closefd=False) as fout:
                    shutil.copyfileobj(fin, fout)
                os.fchmod(dst, stat.S_IMODE(st.st_mode))
                os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
            finally:
                os.close(dst)
        finally:
            os.close(src)
    else:
        raise OSError(errno.EXDEV, "cannot copy a special file across filesystems", name)
    try:
        os.unlink(name, dir_fd=src_fd)
    except OSError as error:
        raise _AgyCopiedError(error.errno, error.strerror, name) from error


def agy_quarantine(
    paths: list[str], home: str | None = None, target: str | None = None
) -> tuple[list[str], str | None]:
    """Move `paths` out of agy's state into a quarantine dir (every level 0700), which nothing loads.

    Returns (the paths actually removed, moved or deleted; the quarantine dir, `target` or a fresh one, or None
    when nothing was moved into it). A path it could not reach or remove is left out, so the caller can retry
    and report it. Each entry is reached through directory fds opened without
    following symlinks, so a parent swapped for a symlink after the scan is skipped and the move or delete never
    acts on a path outside the state dir. Each
    destination level is created and opened by fd with O_NOFOLLOW, so a symlink in the quarantine tree (one an
    earlier pass moved there) fails the move, and a name already taken gets a `.<n>` suffix. An entry that
    can be neither moved nor copied is deleted, so it never stays where host agy loads it.
    """
    state = agy_state_dir(home)
    # why: UTC, like ledger ids, so quarantine dirs and ledger entries sort and match on one clock
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{os.getpid()}-{time.monotonic_ns() % 1000000}"
    root = agy_delegate_dir(home, "quarantine")
    where = target or os.path.join(root, stamp)
    removed: list[str] = []
    moved = False
    try:
        state_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return removed, target
    root_fd = None
    try:
        # why: the quarantine root is delegate's own, outside every dir the sandbox can write; each level below
        # it is created and opened by fd, never by path
        _agy_private_dirs(root, home)
        root_fd = _agy_open_dir(root)
    except OSError:
        pass  # why: no usable quarantine root (a symlink, say): fail toward removal, every entry is deleted
    except BaseException:
        os.close(state_fd)
        raise
    try:
        for path in paths:
            rel = os.path.relpath(path, state)
            try:
                parent, name = _agy_open_parent(state_fd, rel)
            except OSError:
                continue
            try:
                try:
                    if root_fd is None:
                        raise OSError(errno.ENOENT, "no quarantine root", root)
                    dest_fd = _agy_dest_dir(root_fd, [os.path.basename(where)] + rel.split(os.sep)[:-1])
                    try:
                        _agy_move(parent, name, dest_fd, _agy_free_name(dest_fd, name))
                    finally:
                        os.close(dest_fd)
                    moved = True
                except OSError as error:
                    if isinstance(error, _AgyCopiedError):
                        moved = True  # why: the copy is in `where`, so the note names it even if the source stays
                    try:
                        os.unlink(name, dir_fd=parent)
                    except OSError:
                        continue
                removed.append(path)
            finally:
                os.close(parent)
    finally:
        if root_fd is not None:
            os.close(root_fd)
        os.close(state_fd)
    return removed, (where if moved else target)


AGY_JOURNAL = re.compile(r"run-\d+-\d+\.json")
AGY_JOURNAL_TMP = re.compile(r"\.run-\d+-\d+\.tmp")
AGY_JOURNAL_TMP_AGE = 60


def _agy_stale_journal(path: str) -> int | None:
    """An fd holding the lock of a regular journal file no live run holds, else None."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def agy_recover(home: str | None = None, warn=None) -> tuple[list[str], str | None]:
    """Quarantine what killed sandboxed runs (unlocked journals) may have left; return (paths, quarantine dir).

    Only delegate before #77 wrote journals, when sandboxed runs could write the host's conversations/ and brain/;
    runs now write only their box, so this cleans up after such an old run once and finds nothing afterwards.

    A suspect entry absent from the killed run's baseline, or changed since, may be its plant; entries host agy
    made after that run started are moved too, never deleted. A live run's journal is locked and skipped. A stale
    journal is removed only once its quarantine has finished, so an interrupted recovery is redone next time.
    """
    warn = warn or (lambda text: print(text, file=sys.stderr))
    runs = agy_delegate_dir(home, "runs")
    stale: list[tuple[str, int, dict]] = []
    try:
        for name in sorted(os.listdir(runs)) if os.path.isdir(runs) else []:
            path = os.path.join(runs, name)
            if AGY_JOURNAL_TMP.fullmatch(name):
                # why: a run that died before its rename never started agy: nothing to recover. A fresh one may
                # be a live run between creating and locking it, so only an old unlocked one goes.
                fd = _agy_stale_journal(path)
                if fd is not None:
                    if time.time() - os.fstat(fd).st_mtime > AGY_JOURNAL_TMP_AGE:
                        _remove_quietly(path)
                    os.close(fd)
                continue
            fd = _agy_stale_journal(path) if AGY_JOURNAL.fullmatch(name) else None
            if fd is None:
                try:
                    regular = stat.S_ISREG(os.lstat(path).st_mode)
                except OSError:
                    continue  # why: removed by another run's recovery meanwhile
                if not AGY_JOURNAL.fullmatch(name) or not regular:
                    warn(f"delegate: skipping {path}: not a run journal; remove it if you did not put it there")
                continue
            try:
                with os.fdopen(os.dup(fd), "rb") as fh:
                    baseline = json.loads(fh.read() or b"{}").get("baseline") or {}
            except (OSError, ValueError, AttributeError):
                baseline = {}  # why: an unreadable baseline: every suspect is quarantined
            stale.append((path, fd, baseline if isinstance(baseline, dict) else {}))
        if not stale:
            return [], None
        bad: set[str] = set()
        for _path, _fd, baseline in stale:
            bad.update(agy_find_persisted(home, baseline))
        removed, where = agy_quarantine(sorted(bad), home) if bad else ([], None)
        left = sorted({path for _path, _fd, baseline in stale for path in agy_find_persisted(home, baseline)})
        if left:
            # why: keep the journals, so the next run's recovery retries what this one could not remove
            warn("delegate: could not quarantine, still in place (remove them before running host agy): " + ", ".join(left))
            return sorted(removed), where
        for path, _fd, _baseline in stale:
            _remove_quietly(path)
        return sorted(removed), where
    finally:
        for _path, fd, _baseline in stale:
            os.close(fd)


def agy_rules(check: str | None, write: bool = True) -> str:
    """Note appended to every agy prompt: headless agy soft-denies any command it has no allow rule for."""
    commands = ", ".join(f"`{c}`" for c in AGY_READ_COMMANDS)
    if agy_check_rule(check):
        commands += f", and the check `{check}`"
    elif check:
        commands += f" (not the check `{check}`: delegate runs it after your round)"
    tools = (
        "Read, search and edit files with your file tools."
        if write
        else "Read and search files with your file tools; change no file."
    )
    return (
        "\n\n---\nThis is a headless run: every shell command except the ones allowed here is denied, and a denied "
        f"command fails the run. Allowed read-only commands: {commands}. {tools}\n"
    )


def _agy_paths(path: str) -> list[str]:
    """The path as given and its resolved form, so rules match whichever one agy sees."""
    out = [os.path.abspath(path)]
    real = os.path.realpath(path)
    if real not in out:
        out.append(real)
    return out


def agy_settings(
    cwd: str,
    plan: dict | None = None,
    write: bool = True,
    check: str | None = None,
    git_dirs: tuple[str, ...] | list[str] | None = None,
    token_files: tuple[str, ...] | list[str] = (),
) -> dict:
    """Session-only `--settings` for agy: writes only to the unit's paths, read-only commands plus the check,
    no MCP, no web, no commit.

    Workspace edits are auto-approved in accept-edits mode whatever the rules say, so bubblewrap (and the
    post-run scope guard) hold writes to the unit; these rules add what bubblewrap cannot express.
    """
    allow = [f"command({c})" for c in AGY_READ_COMMANDS]
    deny = ["mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)", *AGY_DENY_COMMANDS]
    for gpath in resolve_git_dirs(cwd, git_dirs):
        deny += [f"write_file({p})" for p in _agy_paths(gpath)]
    # why: agy reads its token itself; its file tools never need to
    for token in token_files:
        deny += [f"read_file({p})" for p in _agy_paths(token)]
    if not write:
        deny.append("write_file(*)")
    if plan is not None:
        if write:
            for rel in plan["write"] + plan["outputs"]:
                allow += [f"write_file({p})" for p in _agy_paths(os.path.join(cwd, rel))]
        for rel in plan.get("deny_write", []):
            deny += [f"write_file({p})" for p in _agy_paths(os.path.join(cwd, rel))]
        # why: a denied read also denies the write of the same path
        for rel in plan["deny_read"]:
            deny += [f"read_file({p})" for p in _agy_paths(os.path.join(cwd, rel))]
    rule = agy_check_rule(check)
    if rule:
        allow.append(rule)
    return {
        "agentMode": "accept-edits",
        "toolPermission": "request-review",
        # why: agy's terminal sandbox has no effect nested in bubblewrap (tested with agy 1.6.1)
        "enableTerminalSandbox": False,
        "allowNonWorkspaceAccess": False,
        "artifactReviewPolicy": "always-proceed",
        "disableSlashCommands": True,
        "useG1Credits": False,
        "trustedWorkspaces": [],
        "permissions": {"allow": allow, "deny": deny},
    }


def agy_workspace_mask_targets(cwd: str) -> list[tuple[str, str | None]]:
    """(real path, empty-file content or None for a directory) of every existing workspace file agy would load.

    why: with `trustedWorkspaces = []` agy 1.6.1 print mode still starts the MCP servers and runs the hooks of
    the customization roots (AGY_WORKSPACE_ROOTS) of the cwd and of every ancestor directory, of every plugin in
    their `plugins/`, and of the plugins and skills that their `plugins.json` and `skills.json` point at
    (live-tested for `.agents` and `_agents`), while settings only deny mcp(*).
    """
    found: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    # why: agy works from the physical cwd, delegate keeps a symlinked --cwd as given; walk both chains
    for start in dict.fromkeys((os.path.abspath(cwd), os.path.realpath(cwd))):
        directory = start
        while True:
            for rel, content in AGY_WORKSPACE_MASKS:
                path = os.path.join(directory, rel)
                if not (os.path.isfile(path) if content is not None else os.path.isdir(path)):
                    continue
                # why: bwrap cannot mount on a symlink; bind over what it resolves to
                real = os.path.realpath(path)
                if real not in seen:
                    seen.add(real)
                    found.append((real, content))
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
    return found


def agy_workspace_masks(cwd: str) -> list[str]:
    """bwrap args binding an empty read-only file (or directory) over each agy_workspace_mask_targets() path."""
    args: list[str] = []
    for real, content in agy_workspace_mask_targets(cwd):
        args += ["--ro-bind", make_empty_mcp_file(content) if content is not None else make_empty_dir(), real]
    return args


def _agy_workspace_chain(cwd: str) -> list[str]:
    """Every customization config path agy could load for cwd (AGY_WORKSPACE_MASKS of cwd and each ancestor),
    whether it exists or not, on both the given and the physical cwd chain."""
    found: list[str] = []
    for start in dict.fromkeys((os.path.abspath(cwd), os.path.realpath(cwd))):
        directory = start
        while True:
            found += [os.path.join(directory, rel) for rel, _content in AGY_WORKSPACE_MASKS]
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
    return list(dict.fromkeys(found))


def agy_mask_conflicts(cwd: str, paths: list[str], writes: list[str] | tuple = ()) -> list[str]:
    """The unit paths (relative to cwd) that are, or lie under, a masked workspace path: they would be empty and
    read-only. A write path is refused too when it is, or lies under, a customization config path that does not
    exist yet: the masks only cover paths present at launch, so the run could otherwise create one unmasked."""
    masked = [real for real, _ in agy_workspace_mask_targets(cwd)]
    absent = _agy_workspace_chain(cwd)
    bad = []
    for rel in list(dict.fromkeys(list(paths) + list(writes))):
        targets = masked + (absent if rel in writes else [])
        for candidate in dict.fromkeys((os.path.join(os.path.abspath(cwd), rel), os.path.join(os.path.realpath(cwd), rel))):
            full = os.path.realpath(candidate)
            if any(full == m or full.startswith(m + os.sep) for m in targets) or os.path.normpath(candidate) in targets:
                bad.append(rel)
                break
    return bad


def agy_command(
    agy: str,
    spec: dict,
    prompt: str,
    cwd: str,
    write: bool = True,
    plan: dict | None = None,
    check: str | None = None,
    sandbox: bool = True,
    bwrap: str = "bwrap",
    session: str | None = None,
    git_dirs: tuple[str, ...] | list[str] | None = None,
    home: str | None = None,
    mask_file: str | None = None,
    stage: str | None = None,
    schema: str | None = None,
    box: str | None = None,
) -> list[str]:
    """`agy -p` argv in print mode with JSON output, wrapped in bubblewrap unless --no-sandbox.

    schema is the path of a JSON schema file for `--json-schema`: agy then returns the report as `structured_output`.
    Inside bubblewrap the file is bound read-only, because the skill may sit under the masked $HOME.

    Inside bubblewrap the state directory is a tmpfs (agy_state_layout) with conversations/ and brain/ bound from
    the run's private box (agy_box_open); a shell first copies the private stage (agy_state_stage) into it, then
    execs agy.
    """
    stage = stage if sandbox else None
    state = agy_state_dir(home)
    staged = sorted(n for n in os.listdir(stage) if os.path.isfile(os.path.join(stage, n))) if stage else []
    # why: every staged file (token, settings, db) and any token agy_token_files found stays out of the file tools
    tokens = [os.path.join(root, n) for n in staged for root in (state, agy_stage_path(home))]
    tokens += [t for t in (agy_token_files(home) if stage else []) if t not in tokens]
    model, effort = agy_model(spec)
    settings = agy_settings(cwd, plan=plan, write=write, check=check, git_dirs=git_dirs, token_files=tokens)
    cmd = [
        agy,
        "--output-format",
        "json",
        "--mode",
        "accept-edits",
        "--no-server",
        "--disable-slash-commands",
        "--model",
        model,
    ]
    cmd += ["--effort", effort] if effort else []
    cmd += ["--settings", json.dumps(settings, separators=(",", ":"))]
    cmd += ["--conversation", session] if session else []
    cmd += ["--json-schema", schema] if schema else []
    cmd += ["-p", prompt + agy_rules(check, write)]
    if not sandbox:
        return cmd
    prefix = sandbox_prefix(
        cwd,
        plan,
        write,
        home=home,
        bwrap=bwrap,
        git_dirs=git_dirs,
        binary=agy,
        mask_file=mask_file,
        state_dirs=(),
        extra_args=agy_state_layout(home, stage, box if sandbox else None) + (["--ro-bind", schema, schema] if schema else []),
    )
    if stage:
        # why: cp -a keeps the 0600 copies; they land as regular files on the state tmpfs, never as mounts
        cmd = ["/bin/sh", "-c", '/bin/cp -a "$1"/. "$2"/ && shift 2 && exec "$@"', "delegate-agy", agy_stage_path(home), state] + cmd
    return prefix + agy_workspace_masks(cwd) + cmd


def _agy_envelope(stdout: str) -> dict | None:
    """The JSON envelope of `agy -p --output-format json` (or a stream-json `result` event)."""
    text = stdout.strip()
    for candidate in [text] + text.splitlines()[::-1]:
        try:
            e = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("event") == "result":
            e = e.get("result")
        if isinstance(e, dict) and "status" in e:
            return e
    return None


def _agy_denied(actions) -> str:
    names = []
    for a in actions if isinstance(actions, list) else []:
        if isinstance(a, dict):
            name = a.get("action") or a.get("tool_name") or a.get("display_name") or "tool"
            label = a.get("display_name")
            names.append(f"{name} ({label})" if label and label != name else str(name))
        else:
            names.append(str(a))
    return ", ".join(names) or "a tool"


def parse_agy_events(stdout: str, stderr: str = "", structured: bool = False) -> dict:
    """Usage, conversation id and response from `agy -p --output-format json`.

    agy exits 0 when it soft-denies a tool in headless mode, so `failed` reports a run that must not pass:
    a status other than SUCCESS, `denied_actions`, a denial notice on stderr, or no envelope at all.
    With `structured` (a `--json-schema` run) the report is the envelope's `structured_output` object, returned as
    JSON text; a missing or non-object `structured_output` is a failed report.
    """
    env = _agy_envelope(stdout)
    notices = [line.strip() for line in (stderr or "").splitlines() if AGY_DENIAL.search(line)]
    error = None
    if env is None:
        last = ((stderr or "").strip().splitlines() or [""])[-1]
        error = "agy printed no JSON envelope" + (f": {last}" if last else "")
        env = {}
    elif env.get("status") != "SUCCESS":
        error = env.get("error") or f"agy ended with status {env.get('status')}"
    elif env.get("denied_actions"):
        error = (
            f"agy soft-denied {_agy_denied(env['denied_actions'])} in headless mode and exited 0; "
            "the unit's settings do not allow it"
        )
    elif notices:
        error = f"agy soft-denied a tool in headless mode and exited 0: {notices[-1]}"
    report = env.get("structured_output") if structured else None
    if isinstance(report, dict):
        text = json.dumps(report)
    else:
        text = env.get("response") or ""
        if structured and not error:
            error = "agy returned no structured_output for the report schema (--json-schema); the report failed"
    if error and AUTH_FAILURE.search(f"{error}\n{stderr or ''}"):
        error = f"{error}; {AGY_LOGIN_HINT}"
    usage = env.get("usage") or {}
    return {
        # why: agy counts cache reads inside input_tokens and thinking inside output_tokens (total = input + output)
        "input_tokens": usage.get("input_tokens", 0),
        "cached_tokens": usage.get("cache_read_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "cost_usd": None,
        "turns": env.get("num_turns"),
        "tool_calls": None,
        "session_id": env.get("conversation_id") or None,
        "text": text,
        "error": error,
        "retry_after": None,
        "failed": error is not None,
    }
