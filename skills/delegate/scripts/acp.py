#!/usr/bin/env python3
"""Agent Client Protocol (ACP v1) client for delegate.py: one JSON-RPC 2.0 channel over stdio.

An opt-in transport (`transport = "acp"` on a routing provider) for engines with a native ACP server:
`opencode acp` and `agy acp`. One engine round is one server process inside the same bubblewrap prefix as the
CLI path: `initialize`, `session/new` (or `session/resume`/`session/load` for a later round), the model and
effort from the session's config options, one `session/prompt`, then the process group is killed.

Least privilege: the client advertises no `fs` and no `terminal` capability and sends `mcpServers: []`.
Every `session/request_permission` is answered from the unit scope and fails closed: only an edit or delete
inside a write path and the unit's exact check command are allowed; anything else, including a request that
cannot be parsed, gets the reject option. `scope.guard()` still runs after every round.

The round's transcript (every message in both directions, plus delegate's permission decisions) is the round's
output: parse_transcript() maps it to the usage, tool calls, final text and session id the ledger records.
Standard library only.
"""
from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field

ENGINES = ("opencode", "agy")
TRANSPORTS = ("cli", "acp")
PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 8 << 20  # one JSON-RPC message (one line)
MAX_TRANSCRIPT_BYTES = 64 << 20  # everything one round reads from the server
MAX_STDERR_BYTES = 1 << 20  # the stderr tail kept for errors
HANDSHAKE_TIMEOUT = 120  # seconds for each setup request (initialize, session/new, config)
CANCEL_GRACE = 10  # seconds the server gets to answer session/cancel before its group is killed
CLIENT_INFO = {"name": "delegate", "title": "delegate", "version": "1"}
CLIENT_CAPABILITIES = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
PATH_KINDS = {"edit", "delete"}
COMMAND_KINDS = {"execute"}
CWD_KEYS = ("cwd", "workdir", "Cwd", "workingDirectory", "working_directory", "directory")
PATH_KEYS = ("path", "filePath", "filepath", "file_path", "file", "absolutePath", "absolute_path", "target", "TargetFile")
COMMAND_KEYS = ("command", "cmd", "CommandLine", "commandLine")
# why: OpenCode auto-approves every tool by default; "ask" routes edits and shell commands to
# session/request_permission, and the tools a unit never needs are denied outright
OPENCODE_PERMISSIONS = {
    "edit": "ask",
    "bash": "ask",
    "webfetch": "deny",
    "websearch": "deny",
    "codesearch": "deny",
    "external_directory": "deny",
    "task": "deny",
    "skill": "deny",
    "doom_loop": "deny",
}
# why: OpenCode 2.5.1 appends agent-level rules after the top-level ones and the last match wins, so a host
# agent.build.permission (or a host default_agent) could turn "ask" back into "allow"; the inline config names the
# agent and repeats the rules there, where they land after the host's agent rules
OPENCODE_AGENT = "build"
OPENCODE_CONFIG = json.dumps(
    {
        "mcp": {},
        "permission": OPENCODE_PERMISSIONS,
        "default_agent": OPENCODE_AGENT,
        "agent": {OPENCODE_AGENT: {"permission": OPENCODE_PERMISSIONS}},
    },
    separators=(",", ":"),
)
# The session mode each engine's server must run in: on agy, "default" sends every file edit to
# session/request_permission ("accept-edits" and "auto" approve edits on their own); on OpenCode, the agent above.
SESSION_MODES = {"opencode": OPENCODE_AGENT, "agy": "default"}
WRITE_TIMEOUT = 120  # seconds for one write to the server when the round has no timeout of its own


class ModeChanged(RuntimeError):
    """The session left the mode delegate selected: requests may no longer reach session/request_permission."""


class ProtocolError(RuntimeError):
    """The server broke the protocol or a bound, or a request failed: the round fails and its group is killed."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Launch:
    """One ACP round: the server argv (already wrapped in bubblewrap) and what to send over the channel."""

    argv: list
    prompt: str
    model: str
    effort: str | None = None
    mode: str | None = None
    session: str | None = None
    write: bool = True
    check: str | None = None
    write_roots: list = field(default_factory=list)
    deny_roots: list = field(default_factory=list)
    env: dict = field(default_factory=dict)
    engine: str = ""


def transport_of(spec: dict | None) -> str:
    return (spec or {}).get("transport") or "cli"


def check_transport(engine: str, transport: str | None, where: str) -> str:
    """The provider's transport, defaulting to cli; acp only for an engine with a native ACP server."""
    transport = transport or "cli"
    if transport not in TRANSPORTS:
        raise ValueError(f"{where}: transport {transport!r} is not one of {', '.join(TRANSPORTS)}")
    if transport == "acp" and engine not in ENGINES:
        raise ValueError(
            f"{where}: transport \"acp\" needs a native ACP server; {engine} has none (only {', '.join(ENGINES)})"
        )
    return transport


def rules(check: str | None, write: bool = True) -> str:
    """Note appended to every ACP prompt: what delegate answers to the server's permission requests."""
    edits = "Edit files only inside the paths you were given; an edit anywhere else is rejected." if write else (
        "This is read-only: change no file; every edit is rejected."
    )
    command = f"The only shell command that is allowed is the check `{check}`." if check else (
        "No shell command is allowed."
    )
    return f"\n\n---\nThis is a headless run. {edits} {command} Any other request is rejected.\n"


# --- permission policy ---


def _inside(path: str, roots) -> bool:
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def _real(cwd: str, raw) -> list | None:
    """The entry itself (its parent resolved, the last part not) and what it resolves to, or None when malformed.

    why: a delete or a replacing edit acts on a symlink itself, so a link outside the scope that points into it is
    outside; an edit through it acts on the target, so both must be in scope."""
    if not isinstance(raw, str) or not raw or "\0" in raw:
        return None
    try:
        path = os.path.join(cwd, raw)
        parent, base = os.path.split(os.path.normpath(path))
        entry = os.path.normpath(os.path.join(os.path.realpath(parent), base))
        return [entry, os.path.realpath(path)]
    except (OSError, ValueError):
        return None


def _tool_paths(tool: dict) -> list | None:
    """Every path a permission request names (locations and rawInput), or None when one is malformed."""
    found = []
    locations = tool.get("locations")
    if locations is not None and not isinstance(locations, list):
        return None
    for loc in locations or []:
        if not isinstance(loc, dict) or not isinstance(loc.get("path"), str):
            return None
        found.append(loc["path"])
    content = tool.get("content")
    for item in content if isinstance(content, list) else []:
        # why: a diff names the file it changes; it must be in scope like the locations
        if isinstance(item, dict) and item.get("type") == "diff":
            if not isinstance(item.get("path"), str):
                return None
            found.append(item["path"])
    raw = tool.get("rawInput")
    if isinstance(raw, dict):
        for key in PATH_KEYS:
            if key in raw:
                if not isinstance(raw[key], str):
                    return None
                found.append(raw[key])
    return list(dict.fromkeys(found))


def _tool_command(tool: dict) -> str | None:
    raw = tool.get("rawInput")
    if not isinstance(raw, dict):
        return None
    commands = [raw[k] for k in COMMAND_KEYS if k in raw]
    if len(commands) != 1 or not isinstance(commands[0], str):
        return None
    return commands[0]


def decide(launch: Launch, cwd: str, params) -> dict:
    """{allow, kind, paths, command, reason} for one session/request_permission; fails closed."""
    tool = params.get("toolCall") if isinstance(params, dict) else None
    if not isinstance(tool, dict):
        return {"allow": False, "kind": None, "paths": [], "command": None, "reason": "unparseable request"}
    kind = tool.get("kind") if isinstance(tool.get("kind"), str) else None
    title = tool.get("title") if isinstance(tool.get("title"), str) else None
    out = {"allow": False, "kind": kind, "title": (title or "")[:200], "paths": [], "command": None, "reason": ""}
    if kind in PATH_KINDS:
        paths = _tool_paths(tool)
        if paths is None:
            out["reason"] = "unparseable path"
            return out
        out["paths"] = paths[:20]
        if not launch.write:
            out["reason"] = "read-only round"
            return out
        if not paths:
            out["reason"] = "names no path"
            return out
        for raw in paths:
            reals = _real(cwd, raw)
            if reals is None:
                out["reason"] = f"bad path {raw!r}"
                return out
            if any(_inside(r, launch.deny_roots) or not _inside(r, launch.write_roots) for r in reals):
                out["reason"] = f"outside the write scope: {raw}"
                return out
        out["allow"] = True
        return out
    if kind in COMMAND_KINDS:
        command = _tool_command(tool)
        out["command"] = command[:500] if command else None
        raw = tool.get("rawInput") if isinstance(tool.get("rawInput"), dict) else {}
        where = [raw[k] for k in CWD_KEYS if k in raw]
        if command is None:
            out["reason"] = "unparseable command"
        elif not launch.check or command.strip() != launch.check.strip():
            out["reason"] = "not the unit's check"
        elif any(_real(cwd, w) is None or os.path.realpath(os.path.join(cwd, w)) != os.path.realpath(cwd) for w in where):
            # why: the check is only the check when it runs at the unit root, as delegate runs it
            out["reason"] = "the check must run in the unit root"
        else:
            out["allow"] = True
        return out
    out["reason"] = f"tool kind {kind!r} is not allowed"
    return out


def answer(params, allow: bool) -> dict:
    """The session/request_permission result: allow_once when allowed, else a reject option or cancelled."""
    options = params.get("options") if isinstance(params, dict) else None
    options = [o for o in options if isinstance(o, dict) and isinstance(o.get("optionId"), str)] if isinstance(options, list) else []
    wanted = ("allow_once",) if allow else ("reject_once", "reject_always")
    for kind in wanted:
        for option in options:
            if option.get("kind") == kind:
                return {"outcome": {"outcome": "selected", "optionId": option["optionId"]}}
    # why: no allow_once (allow_always would outlive the request) or no reject option: cancel the request
    return {"outcome": {"outcome": "cancelled"}}


# --- the client ---


class Channel:
    """Bounded newline-delimited JSON-RPC 2.0 over a child's stdin/stdout, recording every message."""

    def __init__(self, proc: subprocess.Popen, deadline: float | None):
        self.proc = proc
        self.deadline = deadline
        self.buffer = b""
        self.read_bytes = 0
        self.transcript: list[str] = []
        self.next_id = 0
        self.pending: set[int] = set()

    def record(self, kind: str, value) -> None:
        self.transcript.append(json.dumps({kind: value}, separators=(",", ":"), sort_keys=True) + "\n")

    def write(self, msg: dict) -> None:
        """Send one message; a write the server does not take before the deadline ends the round as timed out.

        why: a review prompt carries the whole diff, and a server that stops reading would block a plain write
        past any timeout; the write runs in a thread, and the caller kills the process group on timeout."""
        self.record("send", msg)
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
        failure: list = []

        def send() -> None:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except (OSError, ValueError) as error:
                failure.append(error)

        writer = threading.Thread(target=send, daemon=True)
        writer.start()
        limit = WRITE_TIMEOUT if self.deadline is None else max(0.0, self.deadline - time.monotonic())
        writer.join(limit)
        if writer.is_alive():
            raise TimeoutError("write to the ACP server")
        if failure:
            raise ProtocolError(f"the ACP server closed its input: {failure[0]}")

    def request(self, method: str, params: dict) -> int:
        self.next_id += 1
        self.pending.add(self.next_id)
        self.write({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        return self.next_id

    def notify(self, method: str, params: dict) -> None:
        self.write({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, rid, result=None, error=None) -> None:
        msg = {"jsonrpc": "2.0", "id": rid}
        msg.update({"error": error} if error is not None else {"result": result})
        self.write(msg)

    def receive(self, until: float | None) -> dict | None:
        """The next message, or None when until passes; raises ProtocolError on EOF or a malformed message."""
        while True:
            msg = self._next_line(until)
            if msg is not False:
                return msg

    def _next_line(self, until: float | None):
        """One parsed message, None on timeout, or False for a blank line."""
        fd = self.proc.stdout.fileno()
        while b"\n" not in self.buffer:
            if len(self.buffer) > MAX_MESSAGE_BYTES:
                raise ProtocolError(f"an ACP message is over {MAX_MESSAGE_BYTES} bytes")
            wait = None if until is None else until - time.monotonic()
            if wait is not None and wait <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], None if wait is None else min(wait, 1.0))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                code = self.proc.poll()
                raise ProtocolError("the ACP server exited" + (f" with {code}" if code is not None else "") + " mid-round")
            self.read_bytes += len(chunk)
            if self.read_bytes > MAX_TRANSCRIPT_BYTES:
                raise ProtocolError(f"the ACP server wrote over {MAX_TRANSCRIPT_BYTES} bytes in one round")
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\n")
        if len(line) > MAX_MESSAGE_BYTES:
            raise ProtocolError(f"an ACP message is over {MAX_MESSAGE_BYTES} bytes")
        if not line.strip():
            return False
        try:
            msg = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            self.record("malformed", line[:500].decode("utf-8", "replace"))
            raise ProtocolError("the ACP server wrote a line that is not JSON") from None
        self.record("recv", msg)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            raise ProtocolError("the ACP server wrote a message that is not JSON-RPC 2.0")
        has_method, has_id = isinstance(msg.get("method"), str), "id" in msg
        if "method" in msg and not has_method:
            raise ProtocolError("the ACP server sent a method that is not a string")
        if has_id and not _valid_id(msg["id"]):
            # why: JSON-RPC ids are strings, integers or null; a list or object is unhashable, and true == 1
            raise ProtocolError("the ACP server sent an id that is not a string, an integer or null")
        if not has_method:
            if not has_id or ("result" in msg) == ("error" in msg):
                raise ProtocolError("the ACP server wrote a malformed JSON-RPC message")
            if msg["id"] not in self.pending:
                raise ProtocolError(f"the ACP server answered a request delegate never sent ({msg['id']!r})")
            self.pending.discard(msg["id"])
        elif "params" in msg and not isinstance(msg["params"], (dict, list)):
            raise ProtocolError("the ACP server sent malformed params")
        return msg


class Round:
    def __init__(self, launch: Launch, cwd: str, channel: Channel):
        self.launch, self.cwd, self.ch = launch, cwd, channel
        self.session: str | None = None
        self.rejected = 0
        self.cancelled = False
        self.locked = False  # why: set once setup selected the mode; from then on any other mode fails the round

    def watch(self, msg: dict) -> None:
        """Fail the round when a session/update moves the session off the selected mode."""
        if not (self.locked and self.launch.mode) or msg.get("method") != "session/update":
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        if update.get("sessionUpdate") == "current_mode_update":
            mode = update.get("currentModeId", update.get("modeId"))
        elif "configOptions" in update:
            option = _option(update.get("configOptions"), "mode")
            if option is None:
                return  # why: an update that lists no mode option does not change the mode
            mode = option.get("currentValue")
        else:
            return
        if mode != self.launch.mode:
            raise ModeChanged(f"the session left mode {self.launch.mode!r} for {mode!r}; the round was stopped")

    def handle(self, msg: dict) -> None:
        """Answer one request from the server; notifications only land in the transcript."""
        self.watch(msg)
        method = msg.get("method")
        if method is None or "id" not in msg:
            return
        if method == "session/request_permission":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            decision = decide(self.launch, self.cwd, params)
            self.rejected += not decision["allow"]
            self.ch.record("permission", decision)
            self.ch.respond(msg["id"], answer(params, decision["allow"]))
            return
        # why: no fs or terminal capability was advertised; any client method is refused and reported
        self.rejected += 1
        self.ch.record(
            "permission",
            {"allow": False, "kind": method, "title": "", "paths": [], "command": None, "reason": "client method not offered"},
        )
        self.ch.respond(msg["id"], error={"code": -32601, "message": f"method not found: {method}"})

    def call(self, method: str, params: dict, until: float | None):
        """Send a request and serve the server until its response; returns (result, error)."""
        rid = self.ch.request(method, params)
        while True:
            msg = self.ch.receive(until)
            if msg is None:
                return None, {"timeout": True}
            if msg.get("id") == rid and "method" not in msg:
                return msg.get("result"), msg.get("error")
            self.handle(msg)

    def setup(self, until) -> None:
        def step(method, params):
            result, error = self.call(method, params, min(until, time.monotonic() + HANDSHAKE_TIMEOUT) if until else time.monotonic() + HANDSHAKE_TIMEOUT)
            if error is not None:
                if isinstance(error, dict) and error.get("timeout") is True and set(error) == {"timeout"}:
                    raise TimeoutError(method)
                raise ProtocolError(f"{method} failed: {_error_text(error)}", _retry_after(error))
            if not isinstance(result, dict):
                raise ProtocolError(f"{method} returned no object")
            return result

        init = step(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "clientCapabilities": CLIENT_CAPABILITIES, "clientInfo": CLIENT_INFO},
        )
        if init.get("protocolVersion") != PROTOCOL_VERSION:
            raise ProtocolError(f"the ACP server speaks protocol {init.get('protocolVersion')!r}, not {PROTOCOL_VERSION}")
        caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
        base = {"cwd": self.cwd, "mcpServers": []}
        if self.launch.session:
            session_caps = caps.get("sessionCapabilities") if isinstance(caps.get("sessionCapabilities"), dict) else {}
            if "resume" in session_caps:
                opened = step("session/resume", {**base, "sessionId": self.launch.session})
            elif caps.get("loadSession"):
                opened = step("session/load", {**base, "sessionId": self.launch.session})
            else:
                raise ProtocolError("the ACP server can neither resume nor load a session")
            self.session = self.launch.session
        else:
            opened = step("session/new", base)
            self.session = opened.get("sessionId")
            if not isinstance(self.session, str) or not self.session:
                raise ProtocolError("session/new returned no sessionId")
        self.ch.record("session", self.session)
        options = opened.get("configOptions")
        models = opened.get("models")
        if not _option(options, "model") and isinstance(models, dict):
            self.select_model(step, models, self.launch.model)
        else:
            options = self.select(step, options, "model", self.launch.model)
        if self.launch.effort:
            options = self.select(step, options, "thought_level", self.launch.effort)
        if self.launch.mode:
            modes = opened.get("modes")
            if not _option(options, "mode") and isinstance(modes, dict):
                self.select_mode(step, modes, self.launch.mode)
            else:
                self.select(step, options, "mode", self.launch.mode)
        self.locked = True

    def select_mode(self, step, modes: dict, value: str) -> None:
        """The session/set_mode path, for a server that lists modes instead of a mode config option."""
        listed = modes.get("availableModes")
        offered = [m.get("id") for m in listed if isinstance(m, dict)] if isinstance(listed, list) else []
        if value not in offered:
            raise ProtocolError(f"the ACP server does not offer mode {value!r}; it offers: {', '.join(map(str, offered)) or 'none'}")
        if modes.get("currentModeId") != value:
            step("session/set_mode", {"sessionId": self.session, "modeId": value})

    def select_model(self, step, models: dict, value: str) -> None:
        """The older session/set_model path, for a server that lists models instead of a model config option."""
        listed = models.get("availableModels")
        offered = [m.get("modelId") for m in listed if isinstance(m, dict)] if isinstance(listed, list) else []
        if value not in offered:
            raise ProtocolError(f"the ACP server does not offer model {value!r}; it offers: {', '.join(map(str, offered)) or 'none'}")
        if models.get("currentModelId") != value:
            step("session/set_model", {"sessionId": self.session, "modelId": value})

    def select(self, step, options, category: str, value: str):
        """Set the session config option of this category to value; fails when the server does not offer it."""
        options = options if isinstance(options, list) else []
        option = _option(options, category)
        if option is None:
            raise ProtocolError(f"the ACP server offers no {category} option, so {value!r} cannot be chosen")
        listed = option.get("options")
        values = [v.get("value") for v in listed if isinstance(v, dict)] if isinstance(listed, list) else []
        if value not in values:
            raise ProtocolError(
                f"the ACP server does not offer {category} {value!r}; it offers: {', '.join(map(str, values)) or 'none'}"
            )
        if option.get("currentValue") == value:
            return options
        result = step("session/set_config_option", {"sessionId": self.session, "configId": option.get("id"), "value": value})
        # why: a server that answers but keeps another value (a mode above all) must not run the prompt
        current = _option(result.get("configOptions"), category)
        if current is None or current.get("currentValue") != value:
            got = current.get("currentValue") if isinstance(current, dict) else None
            raise ProtocolError(f"session/set_config_option left {category} at {got!r}, not {value!r}")
        return result["configOptions"]

    def prompt(self, until) -> dict | None:
        """Send the prompt and serve the server until its answer; None when the round timed out."""
        params = {"sessionId": self.session, "prompt": [{"type": "text", "text": self.launch.prompt}]}
        self.ch.record("prompt", True)
        rid = self.ch.request("session/prompt", params)
        while True:
            msg = self.ch.receive(until)
            if msg is None:
                break
            if msg.get("id") == rid and "method" not in msg:
                if msg.get("error") is not None:
                    raise ProtocolError(f"session/prompt failed: {_error_text(msg['error'])}", _retry_after(msg["error"]))
                return msg.get("result") if isinstance(msg.get("result"), dict) else {}
            self.handle(msg)
        self.ch.record("timeout", True)
        self.cancelled = True
        grace = time.monotonic() + CANCEL_GRACE
        self.ch.deadline = grace
        self.ch.notify("session/cancel", {"sessionId": self.session})
        while True:
            msg = self.ch.receive(grace)
            if msg is None:
                return None
            if msg.get("id") == rid and "method" not in msg:
                return None
            self.handle(msg)


def _valid_id(value) -> bool:
    return value is None or isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _option(options, category: str) -> dict | None:
    options = options if isinstance(options, list) else []
    return next((o for o in options if isinstance(o, dict) and o.get("category") == category), None)


def _error_text(error) -> str:
    if not isinstance(error, dict):
        return str(error)[:300]
    text = str(error.get("message") or "error")
    data = error.get("data")
    if isinstance(data, dict):
        extra = [f"{k} {data[k]}" for k in ("errorName", "status") if isinstance(data.get(k), (str, int))]
        text += f" ({', '.join(extra)})" if extra else ""
    return text[:500]


def _retry_after(error) -> float | None:
    data = error.get("data") if isinstance(error, dict) else None
    value = data.get("retryAfterMs") if isinstance(data, dict) else None
    return value / 1000 if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def run(launch: Launch, cwd: str, timeout: int | None = None, env: dict | None = None, on_start=None):
    """Run one ACP round; returns (exit code, transcript, stderr, timed out) like delegate.run_engine."""
    proc = subprocess.Popen(
        list(launch.argv),
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env={**(env if env is not None else os.environ), **launch.env},
    )
    if on_start:
        on_start(proc)
    err = bytearray()

    def drain():
        for chunk in iter(lambda: proc.stderr.read1(65536), b""):
            err.extend(chunk)
            del err[:-MAX_STDERR_BYTES]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    until = time.monotonic() + timeout if timeout else None
    channel = Channel(proc, until)
    rnd = Round(launch, cwd, channel)
    code, timed_out = 0, False
    try:
        rnd.setup(until)
        result = rnd.prompt(until)
        if result is None:
            code, timed_out = 124, True
        else:
            channel.record("result", result)
            stop = result.get("stopReason")
            if stop == "cancelled" and rnd.rejected and not rnd.cancelled:
                # why: OpenCode 2.5.1 ends the whole turn as cancelled when a permission is rejected; the round is
                # over, the rejection is reported, and the check and the scope guard judge what it left
                channel.record("stopped", "the engine ended its turn after a rejected request")
            elif stop != "end_turn":
                channel.record("error", f"the round stopped with {stop!r}, not end_turn")
                code = 1
    except TimeoutError as step:
        channel.record("timeout", str(step))
        code, timed_out = 124, True
    except ModeChanged as error:
        channel.record("error", str(error))
        # why: stop the turn first, so nothing runs in the new mode while the group is killed
        if rnd.session:
            channel.deadline = time.monotonic() + 2
            try:
                channel.notify("session/cancel", {"sessionId": rnd.session})
            except (ProtocolError, TimeoutError):
                pass
        code = 1
    except ProtocolError as error:
        channel.record("error", str(error))
        if error.retry_after:
            channel.record("retry_after", error.retry_after)
        code = 1
    except Exception as error:  # noqa: BLE001 - why: no server input may crash delegate past the round's report
        channel.record("error", f"the ACP round failed on unexpected server input: {type(error).__name__}: {error}"[:500])
        code = 1
    finally:
        _kill(proc)
        reader.join(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
    return code, "".join(channel.transcript), bytes(err).decode("utf-8", "replace"), timed_out


# --- transcript parsing ---


def _num(obj: dict, *keys) -> int:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
    return 0


def _usage(obj) -> dict | None:
    """Token counts from an ACP usage object (camelCase or snake_case keys)."""
    if not isinstance(obj, dict):
        return None
    return {
        "input_tokens": _num(obj, "inputTokens", "input_tokens", "promptTokens"),
        "cached_tokens": _num(obj, "cachedReadTokens", "cacheReadTokens", "cache_read_tokens", "cachedTokens"),
        "output_tokens": _num(obj, "outputTokens", "output_tokens") + _num(obj, "thoughtTokens", "thinkingTokens", "thinking_tokens"),
    }


def _text_of(content) -> str:
    if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
        return content["text"]
    return ""


def parse_transcript(stdout: str, stderr: str = "", structured: bool = False) -> dict:
    """Usage, tool calls, permission decisions, session id and final text from a run() transcript.

    Updates before the prompt (a loaded session replays its history) are not this round's. Usage comes from
    the prompt result's `usage`, else agy's `_meta.antigravity.turnUsage`, else the last usage seen in an update;
    a `usage_update` cost in USD becomes cost_usd.
    """
    session, error, text, prompted, result = None, None, "", False, None
    tools: set = set()
    permissions = []
    update_usage, cost, retry_after = None, None, None
    for line in stdout.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or len(item) != 1:
            continue
        (kind, value), = item.items()
        if kind == "session":
            session = value
        elif kind == "prompt":
            prompted = True
        elif kind == "permission":
            permissions.append(value)
        elif kind == "error":
            error = value
        elif kind == "timeout":
            error = error or "the ACP round timed out"
        elif kind == "result":
            result = value
        elif kind == "retry_after" and isinstance(value, (int, float)):
            retry_after = value
        elif kind == "recv" and prompted and isinstance(value, dict) and value.get("method") == "session/update":
            update = (value.get("params") or {}).get("update") if isinstance(value.get("params"), dict) else None
            if not isinstance(update, dict):
                continue
            what = update.get("sessionUpdate")
            if what == "agent_message_chunk":
                text += _text_of(update.get("content"))
            elif what in ("tool_call", "tool_call_update") and isinstance(update.get("toolCallId"), str):
                tools.add(update["toolCallId"])
            elif what == "usage_update":
                c = update.get("cost")
                if isinstance(c, dict) and c.get("currency") == "USD" and isinstance(c.get("amount"), (int, float)):
                    cost = float(c["amount"])
            meta = ((update.get("_meta") or {}).get("antigravity") or {}) if isinstance(update.get("_meta"), dict) else {}
            found = _usage(update.get("usage")) or _usage(meta.get("turnUsage") if isinstance(meta, dict) else None)
            update_usage = found or update_usage
    usage = None
    if isinstance(result, dict):
        meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
        agy = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
        usage = _usage(result.get("usage")) or _usage(agy.get("turnUsage"))
    usage = usage or update_usage or {"input_tokens": 0, "cached_tokens": 0, "output_tokens": 0}
    if error is None and result is None:
        last = ((stderr or "").strip().splitlines() or [""])[-1]
        error = "the ACP round ended without a prompt result" + (f": {last[:200]}" if last else "")
    return {
        **usage,
        "cost_usd": cost,
        "turns": None,
        "tool_calls": len(tools),
        "session_id": session,
        "text": text,
        "error": error,
        "retry_after": retry_after,
        "failed": error is not None,
        "permissions": permissions,
    }
