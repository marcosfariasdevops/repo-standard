#!/usr/bin/env python3
"""Renders portable role prompts in .agents/roles to Claude Code, Codex and Antigravity agents.

Usage: python3 scripts/agents/render.py --write | --check
The role files are the source of truth. Generated files carry a header and are never edited by hand.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

SKIP = {".git", ".claude", ".codex", ".agents", "node_modules", "build", "target", "__pycache__", ".gradle", ".kotlin", ".venv"}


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


def claude_text(entry: dict[str, str]) -> str:
    lines = ["---", f"name: {entry['name']}", f"description: {yaml_quote(description_for(entry))}"]
    tools = entry.get("claude_tools") or entry.get("tools")
    model = entry.get("claude_model") or entry.get("model")
    effort = entry.get("claude_effort") or entry.get("effort")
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


def codex_text(entry: dict[str, str]) -> str:
    desc = description_for(entry).replace("\\", "\\\\").replace('"', '\\"')
    effort = entry.get("codex_effort") or entry.get("claude_effort") or entry.get("effort")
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


def antigravity_text(entry: dict[str, str]) -> str:
    tools = entry.get("antigravity_tools", "read_file, write_file, run_command, send_message")
    lines = ["---", f"name: {entry['name']}", f"description: {yaml_quote(description_for(entry))}"]
    model = entry.get("antigravity_model") or entry.get("antigravity")
    if model:
        lines.append(f"model: {model}")
    lines.append(f"tools: [{tools}]")
    lines.append("---")
    lines.append(f"<!-- Generated from .agents/roles/{entry['role_file']} by scripts/agents/render.py: edit the role, never this file. -->")
    lines.append(entry["body"].rstrip())
    return "\n".join(lines) + "\n"


def rule_name(path: str) -> str:
    return path[: -len("/AGENTS.md")].strip("./").replace("/", "-") or "root"


def expected_files(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    roles = sorted((root / ".agents" / "roles").glob("*.md"))
    for role in roles:
        for entry in role_agents(role):
            name = entry["name"]
            out[f".claude/agents/{name}.md"] = claude_text(entry)
            out[f".codex/agents/{name}.toml"] = codex_text(entry)
            out[f".agents/agents/{name}.md"] = antigravity_text(entry)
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if not args.write and not args.check:
        parser.error("use --write or --check")
    root = Path(__file__).resolve().parents[2]
    expected = expected_files(root)
    if args.write:
        for pattern in (".claude/agents/*.md", ".codex/agents/*.toml", ".agents/agents/*.md", ".agents/rules/*.md"):
            for path in root.glob(pattern):
                if path.relative_to(root).as_posix() not in expected:
                    path.unlink()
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
    for pattern in (".claude/agents/*.md", ".codex/agents/*.toml", ".agents/agents/*.md", ".agents/rules/*.md"):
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
