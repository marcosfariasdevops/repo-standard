#!/usr/bin/env python3
"""Engine adapters for delegate.py: opencode, codex and claude.

Each adapter knows how to build a sandboxed CLI invocation, continue an engine session,
and parse JSON event output into a normalized summary dict.
"""
from __future__ import annotations

import atexit
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scope as scoping  # noqa: E402

ENGINES = ["opencode", "codex", "claude"]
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
}

PROFILE = "delegate"
CODEX_CHECK_SERVER = "delegate_check"
CLAUDE_CHECK_SERVER = "delegate-check"
CLAUDE_CHECK_TOOL = f"mcp__{CLAUDE_CHECK_SERVER}__run_check"
FREE_EXTRA = {"opencode/big-pickle"}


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
) -> list[str]:
    """Bubblewrap argv holding OpenCode to its scope while isolating $HOME and keeping .git read-only."""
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
        if not os.path.exists(sock):
            continue
        real = os.path.realpath(sock)
        if real in seen_sockets:
            continue
        seen_sockets.add(real)
        cmd += ["--ro-bind", mask(), sock]
    home_under_cwd = _is_under(home, cwd) or _is_under(home, cwd, resolve=False)
    isolate_home = os.path.isdir(home) and os.path.realpath(home) != os.sep and not home_under_cwd
    if isolate_home:
        cmd += ["--tmpfs", home]
        for path in _home_ro_binds(home, binary):
            cmd += ["--ro-bind", path, path]
        cwd_under_home = _is_under(cwd, home) or _is_under(cwd, home, resolve=False)
        if cwd_under_home and not (write and plan is None):
            cmd += ["--ro-bind", cwd, cwd]
    for rel in (".local/share/opencode", ".local/state/opencode", ".cache/opencode", ".config/opencode"):
        path = os.path.join(home, rel)
        if os.path.isdir(path):
            cmd += ["--bind", path, path]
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
