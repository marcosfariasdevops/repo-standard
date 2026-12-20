#!/usr/bin/env python3
"""Renders harness-neutral role prompts in .agents/roles to configured tool targets.

Usage: python3 scripts/agents/render.py --write | --check
The role files are the source of truth. Generated files carry a header and are never edited by hand.
"""
from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path

SKIP = {
    ".git",
    ".claude",
    ".codex",
    ".agents",
    "templates",
    "node_modules",
    "build",
    "target",
    "__pycache__",
    ".gradle",
    ".kotlin",
    ".venv",
}
VALID_TARGETS = {"claude", "codex", "antigravity"}
DEFAULT_TARGETS = ["claude", "codex"]
TIER_DEFAULTS = {
    "claude": {
        "light": {"tools": "Read, Grep, Glob, Bash, Write", "model": "haiku", "effort": "low"},
        "standard": {"tools": "Read, Grep, Glob, Bash, Write", "model": "sonnet", "effort": "high"},
        "deep": {"tools": "Read, Grep, Glob, Bash, Write", "model": "opus", "effort": "xhigh"},
    },
    "codex": {
        "light": {"effort": "low"},
        "standard": {"effort": "medium"},
        "deep": {"effort": "high"},
    },
    "antigravity": {
        "light": {"tools": "read_file, write_file, run_command, send_message", "model": "flash"},
        "standard": {"tools": "read_file, write_file, run_command, send_message", "model": "inherit"},
        "deep": {"tools": "read_file, write_file, run_command, send_message", "model": "pro"},
    },
}
MANAGED_GLOBS = (
    ".claude/agents/*.md",
    ".codex/agents/*.toml",
    ".agents/agents/*.md",
    ".agents/rules/*.md",
)
MANAGED_DIRS = (
    ".claude/agents",
    ".codex/agents",
    ".agents/agents",
    ".agents/rules",
)


def parse_frontmatter(text: str) -> tuple[dict[str, str], list[dict[str, str]], str]:
    if not text.startswith("---\n"):
        raise ValueError("missing front matter")
    _start, rest = text.split("---\n", 1)
    try:
        fm_text, body = rest.split("\n---\n", 1)
    except ValueError as exc:
        raise ValueError("unterminated front matter") from exc
    meta: dict[str, str] = {}
    variants: list[dict[str, str]] = []
    for line in fm_text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ": " not in line and not line.endswith(":"):
            raise ValueError(f"invalid front matter line: {line!r}")
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if key == "variant":
            item: dict[str, str] = {}
            words = value.split()
            if not words:
                raise ValueError("empty variant")
            item["name"] = words[0]
            for word in words[1:]:
                if "=" not in word:
                    raise ValueError(f"variant setting must be key=value: {word!r}")
                k, v = word.split("=", 1)
                item[k] = v
            variants.append(item)
        else:
            meta[key] = value
    return meta, variants, body


def role_agents(path: Path) -> list[dict[str, str]]:
    meta, variants, body = parse_frontmatter(path.read_text())
    if "name" not in meta or "description" not in meta:
        raise ValueError(f"{path}: front matter needs name and description")
    entries = [dict(meta, body=body, role_file=path.name)]
    for variant in variants:
        entry = dict(meta)
        entry.update({k: v for k, v in variant.items() if k != "name"})
        entry["name"] = variant["name"]
        entry["body"] = body
        entry["role_file"] = path.name
        entries.append(entry)
    return entries


def description_for(entry: dict[str, str]) -> str:
    desc = entry["description"]
    if entry.get("tier") and "Review tier:" not in desc:
        desc = f"{desc} Review tier: {entry['tier']}."
    return desc


def yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def load_agent_settings(root: Path) -> tuple[list[str], dict]:
    cfg_path = root / ".standard.toml"
    if not cfg_path.is_file():
        return list(DEFAULT_TARGETS), {}
    cfg = tomllib.loads(cfg_path.read_text())
    raw_agents = cfg.get("agents")
    if raw_agents is None:
        targets = list(DEFAULT_TARGETS)
        adapters = cfg.get("agent_adapters", {})
    elif isinstance(raw_agents, list):
        targets = [str(x) for x in raw_agents]
        adapters = cfg.get("agent_adapters", {})
    elif isinstance(raw_agents, dict):
        raw_targets = raw_agents.get("targets", DEFAULT_TARGETS)
        targets = [str(x) for x in raw_targets]
        adapters = raw_agents
    else:
        raise ValueError(".standard.toml: agents must be an array or table")
    unknown = [t for t in targets if t not in VALID_TARGETS]
    if unknown:
        raise ValueError(f".standard.toml: unknown agent target(s): {', '.join(unknown)}")
    return targets, adapters if isinstance(adapters, dict) else {}


def adapter_value(entry: dict[str, str], target: str, key: str, adapters: dict, fallback: str = "") -> str:
    explicit = entry.get(f"{target}_{key}") or entry.get(key)
    if explicit:
        return explicit
    tier = entry.get("tier", "standard")
    target_cfg = adapters.get(target, {})
    if isinstance(target_cfg, dict):
        tier_cfg = target_cfg.get(tier, {})
        if isinstance(tier_cfg, dict) and key in tier_cfg:
            return str(tier_cfg[key])
    return TIER_DEFAULTS.get(target, {}).get(tier, {}).get(key, fallback)


def claude_text(entry: dict[str, str], adapters: dict) -> str:
    lines = ["---", f"name: {entry['name']}", f"description: {yaml_quote(description_for(entry))}"]
    tools = adapter_value(entry, "claude", "tools", adapters, "Read, Grep, Glob, Bash, Write")
    model = adapter_value(entry, "claude", "model", adapters)
    effort = adapter_value(entry, "claude", "effort", adapters)
    if tools:
        lines.append(f"tools: {tools}")
    if model:
        lines.append(f"model: {model}")
    if effort:
        lines.append(f"effort: {effort}")
    lines.append("---")
    lines.append(f"<!-- Generated from .agents/roles/{entry['role_file']} by scripts/agents/render.py: edit the role, never this file. -->")
    lines.append(entry["body"].rstrip())
    return "\n".join(lines) + "\n"


def codex_text(entry: dict[str, str], adapters: dict) -> str:
    desc = description_for(entry).replace("\\", "\\\\").replace('"', '\\"')
    effort = adapter_value(entry, "codex", "effort", adapters)
    lines = [
        f"# Generated from .agents/roles/{entry['role_file']} by scripts/agents/render.py: edit the role, never this file.",
        f'name = "{entry["name"]}"',
        f'description = "{desc}"',
    ]
    if effort:
        lines.append(f'model_reasoning_effort = "{effort}"')
    lines.append("developer_instructions = '''")
    lines.append(entry["body"].rstrip())
    lines.append("'''")
    return "\n".join(lines) + "\n"


def antigravity_text(entry: dict[str, str], adapters: dict) -> str:
    tools = adapter_value(entry, "antigravity", "tools", adapters, "read_file, write_file, run_command, send_message")
    lines = ["---", f"name: {entry['name']}", f"description: {yaml_quote(description_for(entry))}"]
    model = adapter_value(entry, "antigravity", "model", adapters)
    if model:
        lines.append(f"model: {model}")
    policy = adapter_value(entry, "antigravity", "command_execution_policy", adapters)
    if policy:
        if policy not in COMMAND_POLICIES:
            raise ValueError(f"{entry['name']}: command_execution_policy {policy!r} is not one of {', '.join(COMMAND_POLICIES)}")
        lines.append(f"commandExecutionPolicy: {policy}")
    lines.append(f"tools: [{tools}]")
    lines.append("---")
    lines.append(f"<!-- Generated from .agents/roles/{entry['role_file']} by scripts/agents/render.py: edit the role, never this file. -->")
    lines.append(entry["body"].rstrip())
    return "\n".join(lines) + "\n"


MCP_SERVER_REL = "skills/delegate/scripts/run_check_mcp.py"
MCP_CHECK_REL = "scripts/check/gate.sh"
MCP_LAUNCH = 'root=$(git rev-parse --show-toplevel) && exec python3 "$root/%s" "$root" "sh %s"' % (MCP_SERVER_REL, MCP_CHECK_REL)


MCP_FILE = ".agents/mcp_config.json"
MCP_KEY = "run_check"
COMMAND_POLICIES = ("off", "auto", "eager", "sandbox")


def antigravity_mcp_entry(root: Path, targets: list[str]) -> dict | None:
    """The `run_check` server entry; only with the antigravity target and when the repo ships the server and the gate."""
    if "antigravity" not in targets:
        return None
    if not (root / MCP_SERVER_REL).is_file() or not (root / MCP_CHECK_REL).is_file():
        return None
    return {"command": "sh", "args": ["-c", MCP_LAUNCH]}


def load_mcp(root: Path) -> tuple[dict | None, str | None]:
    """The user's MCP file as a dict (None when absent) and a problem text when it cannot be managed."""
    path = root / MCP_FILE
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return None, f"{MCP_FILE} is not valid JSON ({exc}); left untouched"
    servers = data.get("mcpServers", {}) if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return None, f"{MCP_FILE} has no usable mcpServers object; left untouched"
    return data, None


def mcp_problems(root: Path, entry: dict | None) -> list[str]:
    data, problem = load_mcp(root)
    if problem:
        # why: with the target off the file is the user's own; --check runs in every downstream repo
        return [problem] if entry is not None else []
    current = (data or {}).get("mcpServers", {}).get(MCP_KEY)
    if entry is not None and data is None:
        return [f"missing {MCP_FILE}; run: python3 scripts/agents/render.py --write"]
    if current != entry:
        return [f"out of step: {MCP_FILE} entry {MCP_KEY}; run: python3 scripts/agents/render.py --write"]
    return []


def write_mcp(root: Path, entry: dict | None) -> None:
    """Add, update or remove only the `run_check` key; every other key and server stays as the user wrote it."""
    data, problem = load_mcp(root)
    if problem:
        if entry is not None:
            print(f"agents: {problem}")
        return
    path = root / MCP_FILE
    if entry is not None and data is not None and data.get("mcpServers", {}).get(MCP_KEY) == entry:
        # why: already in step; keep the user's own formatting, bytes and mtime
        return
    if entry is not None:
        data = data if data is not None else {}
        data.setdefault("mcpServers", {})[MCP_KEY] = entry
    elif data is not None and MCP_KEY in data.get("mcpServers", {}):
        del data["mcpServers"][MCP_KEY]
        if data == {"mcpServers": {}}:
            path.unlink()
            return
    else:
        return
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def rule_name(path: str) -> str:
    return path[: -len("/AGENTS.md")].strip("./").replace("/", "-") or "root"


def expected_files(root: Path) -> dict[str, str]:
    targets, adapters = load_agent_settings(root)
    target_set = set(targets)
    out: dict[str, str] = {}
    roles = sorted((root / ".agents" / "roles").glob("*.md"))
    for role in roles:
        for entry in role_agents(role):
            name = entry["name"]
            if "claude" in target_set:
                out[f".claude/agents/{name}.md"] = claude_text(entry, adapters)
            if "codex" in target_set:
                out[f".codex/agents/{name}.toml"] = codex_text(entry, adapters)
            if "antigravity" in target_set:
                out[f".agents/agents/{name}.md"] = antigravity_text(entry, adapters)
    if "antigravity" in target_set:
        nested: list[str] = []
        for path in sorted(root.rglob("AGENTS.md")):
            rel = path.relative_to(root).as_posix()
            if rel == "AGENTS.md" or any(part in SKIP for part in path.relative_to(root).parts[:-1]):
                continue
            nested.append(rel)
        for rel in sorted(nested):
            dirname = rel[: -len("/AGENTS.md")]
            name = rule_name(rel)
            out[f".agents/rules/{name}.md"] = (
                "---\n"
                "trigger: glob\n"
                f'globs: "{dirname}/**"\n'
                "---\n"
                f"<!-- Generated from {rel} by scripts/agents/render.py: edit that file, never this one. -->\n"
                f"@[{rel}](../../{rel})\n"
            )
    return out


def prune_empty_dirs(root: Path) -> None:
    for rel_dir in MANAGED_DIRS:
        path = root / rel_dir
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not args.write and not args.check:
        parser.error("use --write or --check")
    root = Path(__file__).resolve().parents[2]
    expected = expected_files(root)
    mcp_entry = antigravity_mcp_entry(root, load_agent_settings(root)[0])
    if args.write:
        for pattern in MANAGED_GLOBS:
            for path in root.glob(pattern):
                if path.relative_to(root).as_posix() not in expected:
                    path.unlink()
        prune_empty_dirs(root)
        write_mcp(root, mcp_entry)
        for rel, text in expected.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        print(f"agents: rendered {len(expected)} files")
        return 0
    problems = []
    for rel, text in expected.items():
        target = root / rel
        if not target.is_file():
            problems.append(f"missing {rel}; run: python3 scripts/agents/render.py --write")
        elif target.read_text() != text:
            problems.append(f"out of step: {rel}; edit .agents/roles or AGENTS.md and run: python3 scripts/agents/render.py --write")
    problems += mcp_problems(root, mcp_entry)
    for pattern in MANAGED_GLOBS:
        for path in root.glob(pattern):
            rel = path.relative_to(root).as_posix()
            if rel not in expected:
                problems.append(f"extra generated agent file: {rel}; remove it or add its role")
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print("agents: generated files are in step")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
