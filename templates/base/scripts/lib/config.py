#!/usr/bin/env python3
"""Shared .standard.toml config and slug helpers for workflow scripts."""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

STOP_WORDS = {
    "a",
    "an",
    "the",
    "to",
    "of",
    "and",
    "or",
    "for",
    "in",
    "on",
    "by",
    "with",
    "it",
    "its",
    "is",
    "from",
    "into",
    "at",
    "as",
}


def load_config(root: Path | None = None) -> dict:
    base = root if root is not None else Path(__file__).resolve().parents[2]
    cfg = base / ".standard.toml"
    if not cfg.is_file():
        return {}
    return tomllib.loads(cfg.read_text())


def slugify(text: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP_WORDS]
    return "-".join(words[:4])


def format_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "\n".join(str(x) for x in value)
    return str(value)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("usage: config.py get <key> [default] | slug <text>", file=sys.stderr)
        return 2
    cmd = args[0]
    if cmd == "get":
        if len(args) not in (2, 3):
            print("usage: config.py get <key> [default]", file=sys.stderr)
            return 2
        key = args[1]
        default = args[2] if len(args) == 3 else None
        cfg = load_config()
        if key in cfg and cfg[key] is not None:
            print(format_value(cfg[key]))
            return 0
        if default is not None:
            print(default)
            return 0
        return 1
    if cmd == "slug":
        if len(args) < 2:
            print("usage: config.py slug <text>", file=sys.stderr)
            return 2
        print(slugify(" ".join(args[1:])))
        return 0
    print(f"config.py: unknown command {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
