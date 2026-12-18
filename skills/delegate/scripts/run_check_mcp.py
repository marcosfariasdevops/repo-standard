#!/usr/bin/env python3
"""A one-tool MCP server (stdio) that runs a delegated unit's check outside the agent's sandbox.

Usage: run_check_mcp.py <cwd> <command>
"""
from __future__ import annotations

import json
import subprocess
import sys

TOOL = "run_check"
MAX_LINES = 200
TIMEOUT_S = 1800


def describe() -> dict:
    return {
        "name": TOOL,
        "description": "Verify this unit: runs its build and tests as the orchestrator set them, "
        "and returns the exit code and the output's last lines.",
        "inputSchema": {"type": "object", "properties": {}},
    }


def run(cwd: str, command: str) -> tuple[int, str]:
    try:
        r = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT_S)
        code, out = r.returncode, (r.stdout + r.stderr)
    except subprocess.TimeoutExpired as e:
        code, out = 124, f"{e.stdout or ''}{e.stderr or ''}\ntimed out after {TIMEOUT_S}s"
    lines = out.splitlines()
    if len(lines) > MAX_LINES:
        lines = [f"[{len(lines) - MAX_LINES} earlier lines cut]"] + lines[-MAX_LINES:]
    return code, f"exit {code}\n" + "\n".join(lines)


def handle(msg: dict, cwd: str, command: str) -> dict | None:
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        version = (msg.get("params") or {}).get("protocolVersion", "2025-06-18")
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "delegate-check", "version": "1"},
        }
    if method == "tools/list":
        return {"tools": [describe()]}
    if method == "tools/call":
        name = (msg.get("params") or {}).get("name")
        if name != TOOL:
            return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}
        code, text = run(cwd, command)
        return {"content": [{"type": "text", "text": text}], "isError": code != 0}
    return {}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    cwd, command = argv
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        result = handle(msg, cwd, command)
        if result is not None:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
