#!/usr/bin/env python3
"""Checks relative Markdown links in the repository. No third-party dependencies."""
from __future__ import annotations

import re
import sys
from pathlib import Path

LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
SKIP_DIRS = {".git", ".agent-delegate", "node_modules", ".venv", "build", "target", "__pycache__", ".gradle", ".kotlin"}


def main() -> int:
    root = Path(__file__).resolve().parents[2]
    bad = 0
    for path in sorted(root.rglob("*.md")):
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        text = path.read_text(errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            for match in LINK.finditer(line):
                target = match.group(1)
                if target.startswith(("http://", "https://", "mailto:", "#", "{{")):
                    continue
                target = target.split("#", 1)[0]
                if not target:
                    continue
                candidate = (path.parent / target).resolve()
                try:
                    candidate.relative_to(root)
                except ValueError:
                    print(f"{path.relative_to(root)}:{lineno}: link leaves the repository: {target}")
                    bad = 1
                    continue
                if not candidate.exists():
                    print(f"{path.relative_to(root)}:{lineno}: missing link target: {target}")
                    bad = 1
    if bad:
        return 1
    print("docs: links ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
