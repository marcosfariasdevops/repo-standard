#!/usr/bin/env python3
"""Standalone lock check for a repository that follows repo-standard.

Verifies .standard.lock against the files on disk. The standard checkout has the full sync tool.
"""
from __future__ import annotations

import hashlib
import os
import re
import sys
import tomllib
from pathlib import Path

BOUNDARY = re.compile(r"<!-- standard:begin ([a-zA-Z0-9_-]+) -->(.*?)<!-- standard:end \1 -->", re.DOTALL)


def sha(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    cfg_path = root / ".standard.toml"
    lock_path = root / ".standard.lock"
    if not cfg_path.is_file() or not lock_path.is_file():
        print("standard: missing .standard.toml or .standard.lock", file=sys.stderr)
        return 1
    try:
        cfg = tomllib.loads(cfg_path.read_text())
    except tomllib.TOMLDecodeError as exc:
        print(f"standard: invalid .standard.toml: {exc}", file=sys.stderr)
        return 1
    for key in ("version", "name", "forge", "integration_branch", "release_branch", "profile"):
        if key not in cfg:
            print(f"standard: .standard.toml missing {key}", file=sys.stderr)
            return 1
    if cfg["forge"] != "github":
        print(f"standard: forge must be github, got {cfg['forge']!r}", file=sys.stderr)
        return 1
    problems: list[str] = []
    lines = lock_path.read_text().splitlines()
    if not lines or lines[0] != "# repo-standard lock v1":
        print("standard: invalid .standard.lock header", file=sys.stderr)
        return 1
    for line in lines[1:]:
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if parts[0] == "file" and len(parts) == 3:
            _kind, rel, want = parts
            path = root / rel
            if not path.is_file():
                problems.append(f"missing {rel}")
                continue
            got = sha(path.read_text())
            if got != want:
                problems.append(f"changed {rel}")
            if (rel.startswith("scripts/") or rel.endswith(".sh") or rel.endswith(".py")) and not os.access(path, os.X_OK):
                problems.append(f"not executable {rel}")
        elif parts[0] == "block" and len(parts) == 4:
            _kind, rel, block, want = parts
            path = root / rel
            if not path.is_file():
                problems.append(f"missing {rel}")
                continue
            found = {m.group(1): m.group(2) for m in BOUNDARY.finditer(path.read_text())}
            if block not in found:
                problems.append(f"missing block {block} in {rel}")
            elif sha(found[block]) != want:
                problems.append(f"changed block {block} in {rel}")
        else:
            problems.append(f"invalid lock line: {line}")
    for p in problems:
        print(p)
    if problems:
        print("standard: drift found; run standard.py sync <repo> from the repo-standard checkout", file=sys.stderr)
        return 1
    print(f"standard: matches version {cfg['version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
