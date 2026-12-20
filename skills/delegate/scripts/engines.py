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
import stat
import subprocess
import sys
import tempfile
import time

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
# Host state that must persist across runs (resume, plans): the only subdirectories bound writable.
AGY_RW_DIRS = ("conversations", "brain")
# Subdirectories agy writes but nothing needs kept: an empty tmpfs each run (media_cas can grow large).
AGY_SCRATCH_DIRS = ("log", "crashes", "media_cas")
# Subdirectories agy reads and rewrites (default project ID, conversation metadata): copied in, writes discarded.
AGY_COPY_DIRS = ("cache", "implicit", "presence")
# Names host agy loads as config or code; created in AGY_RW_DIRS during a run, they are removed and fail it.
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


def agy_state_layout(home: str | None = None, stage: str | None = None) -> list[str]:
    """bubblewrap arguments that rebuild ~/.gemini/antigravity-cli as a tmpfs directory.

    Only AGY_RW_DIRS are bound writable, so conversations persist; AGY_SCRATCH_DIRS get an empty tmpfs and
    AGY_COPY_DIRS a discarded copy from the stage; every
    other subdirectory (bin, builtin, plugin_data, updater, unknown future ones) is bound read-only, because host
    agy runs code from them outside any sandbox. Relative symlinks are recreated. Top-level files, the token and
    conversation_summaries.db among them, are copied in from the private stage as regular files: agy's token
    rename stays inside one filesystem, and the WAL-mode db never shares a host file with a sandbox WAL.
    """
    state = agy_state_dir(home)
    if not os.path.isdir(state):
        return []
    args = ["--tmpfs", state]
    for name in sorted(os.listdir(state)):
        path = os.path.join(state, name)
        if os.path.islink(path):
            target = os.readlink(path)
            if not os.path.isabs(target) and ".." not in target.split(os.sep):
                args += ["--symlink", target, path]
        elif name in AGY_SCRATCH_DIRS and os.path.isdir(path):
            args += ["--tmpfs", path]
        elif name in AGY_COPY_DIRS and os.path.isdir(path):
            continue  # why: the stage carries a copy; the wrapper's cp recreates it on the state tmpfs
        elif name in AGY_RW_DIRS and os.path.isdir(path):
            args += ["--bind", path, path]
        elif os.path.isdir(path):
            args += ["--ro-bind", path, path]
    if stage:
        args += ["--ro-bind", stage, agy_stage_path(home)]
    return args


def agy_stage_path(home: str | None = None) -> str:
    return os.path.join(os.path.abspath(home or os.path.expanduser("~")), AGY_STAGE)


def agy_state_stage(home: str | None = None, env: dict | None = None) -> str:
    """A private 0700 dir with 0600 copies of the top-level state files the sandbox gets as regular files.

    Lives in $XDG_RUNTIME_DIR when set (a per-user tmpfs), so a killed run leaves no copy on disk. The host token
    is never mounted; agy refreshes into the sandbox's copy, which is discarded after the run (Google refresh
    tokens do not rotate, so the host file stays valid). Removed again if a copy fails.
    """
    env = os.environ if env is None else env
    runtime = env.get("XDG_RUNTIME_DIR")
    state = agy_state_dir(home)
    tmp = tempfile.mkdtemp(prefix="delegate-agy-stage-", dir=runtime if runtime and os.path.isdir(runtime) else None)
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
    following symlinks, so a parent swapped for a symlink after the scan is skipped (agy_scan_persisted's next
    pass finds the symlink itself) and the move or delete never acts on a path outside the state dir. Each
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


AGY_SCAN_PASSES = 3


def agy_scan_persisted(
    home: str | None = None, baseline: dict | None = None
) -> tuple[list[str], str | None, list[str]]:
    """Quarantine the suspect entries a run left in the writable state dirs.

    Returns (paths removed, quarantine dir or None if nothing was moved, suspect paths still in place).
    `baseline` is agy_suspects() taken before the run: entries in it, unchanged at the same path, were there
    before the run (host agy's own) and stay. Each pass rescans, so an entry skipped because its parent was
    swapped for a symlink is retried at its path (restored or not) and the swapped-in symlink is caught too;
    after AGY_SCAN_PASSES a last scan names what is still in place. Idempotent.
    """
    removed: list[str] = []
    where = None
    for _ in range(AGY_SCAN_PASSES):
        bad = agy_find_persisted(home, baseline)
        if not bad:
            return sorted(removed), where, []
        gone, target = agy_quarantine(bad, home, where)
        where = where or target
        removed += [path for path in gone if path not in removed]
    return sorted(removed), where, agy_find_persisted(home, baseline)


AGY_JOURNAL = re.compile(r"run-\d+-\d+\.json")
AGY_JOURNAL_TMP = re.compile(r"\.run-\d+-\d+\.tmp")
AGY_JOURNAL_TMP_AGE = 60


def agy_journal_open(baseline: dict, home: str | None = None) -> tuple[str, int]:
    """Record a sandboxed run and its baseline, locked while the run lives; a later run recovers it if killed.

    Written and locked under a temporary name recovery never reads as a journal, then renamed, so a concurrent
    agy_recover() never sees it unlocked or empty.
    """
    runs = agy_delegate_dir(home, "runs")
    _agy_private_dirs(runs, home)
    name = f"run-{os.getpid()}-{time.time_ns()}"
    tmp, path = os.path.join(runs, f".{name}.tmp"), os.path.join(runs, f"{name}.json")
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        os.write(fd, json.dumps({"baseline": baseline}).encode())
        os.fsync(fd)
        os.rename(tmp, path)
    except BaseException:
        os.close(fd)
        _remove_quietly(tmp)
        raise
    return path, fd


def agy_journal_close(journal: tuple[str, int] | None, keep: bool = False) -> None:
    """Release a run journal; keep=True leaves the file (unlocked) for the next run's agy_recover()."""
    if journal is None:
        return
    path, fd = journal
    if not keep:
        _remove_quietly(path)
    os.close(fd)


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


def agy_mask_conflicts(cwd: str, paths: list[str]) -> list[str]:
    """The unit paths (relative to cwd) that are, or lie under, a masked workspace path: they would be empty and read-only."""
    masked = [real for real, _ in agy_workspace_mask_targets(cwd)]
    bad = []
    for rel in paths:
        for candidate in dict.fromkeys((os.path.join(os.path.abspath(cwd), rel), os.path.join(os.path.realpath(cwd), rel))):
            full = os.path.realpath(candidate)
            if any(full == m or full.startswith(m + os.sep) for m in masked):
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
) -> list[str]:
    """`agy -p` argv in print mode with JSON output, wrapped in bubblewrap unless --no-sandbox.

    schema is the path of a JSON schema file for `--json-schema`: agy then returns the report as `structured_output`.
    Inside bubblewrap the file is bound read-only, because the skill may sit under the masked $HOME.

    Inside bubblewrap the state directory is a tmpfs (agy_state_layout); a shell first copies the private
    stage (agy_state_stage) into it, then execs agy.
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
        extra_args=agy_state_layout(home, stage) + (["--ro-bind", schema, schema] if schema else []),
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
