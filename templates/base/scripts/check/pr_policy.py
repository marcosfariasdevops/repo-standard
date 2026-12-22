#!/usr/bin/env python3
"""Checks a pull request's branch, base and body against the standard.

Reads PR_HEAD_REF, PR_BASE_REF, PR_AUTHOR and PR_BODY from the environment, or
--head/--base/--author/--body-file.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import config  # noqa: E402

TYPES = "feat|fix|docs|chore|refactor|test|perf|build|ci|style|revert"
BRANCH = re.compile(rf"^({TYPES})/([0-9]+)-[a-z0-9][a-z0-9-]*$")
MILESTONE = re.compile(r"^milestone/([0-9]+)-[a-z0-9][a-z0-9-]*$")
CLOSE = re.compile(r"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s+#([0-9]+)\b")
DEPENDABOT = "dependabot[bot]"
TOOL = re.compile(r"(?i)(generated (with|by)|tool:|authored (with|by)|🤖 generated with)")


def fail(message: str) -> int:
    print(f"pr-policy: {message}", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--head", default=os.environ.get("PR_HEAD_REF", ""))
    parser.add_argument("--base", default=os.environ.get("PR_BASE_REF", ""))
    parser.add_argument("--author", default=os.environ.get("PR_AUTHOR", ""))
    parser.add_argument("--body-file")
    args = parser.parse_args()
    body = Path(args.body_file).read_text() if args.body_file else os.environ.get("PR_BODY", "")
    root = Path(__file__).resolve().parents[2]
    cfg = config.load_config(root)
    integration = cfg["integration_branch"]
    release = cfg["release_branch"]

    head, base = args.head, args.base
    if not head or not base:
        return fail("head/base ref is empty")
    # Dependabot cannot follow the branch and body rules. The author comes from GitHub, so a
    # person cannot use the branch name to skip them.
    if args.author == DEPENDABOT and head.startswith("dependabot/"):
        if base != integration:
            return fail(f"{head} must target {integration}, not {base}; apply the update there")
        print(f"pr-policy: ok ({head} -> {base}, Dependabot)")
        return 0
    if head in (integration, release) or head.startswith("milestone/"):
        if not base:
            return fail("missing base")
    normal = BRANCH.match(head)
    milestone = MILESTONE.match(head)
    if normal:
        if base != integration and not base.startswith("milestone/"):
            return fail(f"{head} must target {integration} or a milestone/* branch, not {base}")
        issue = normal.group(2)
        found = {m.group(3) for m in CLOSE.finditer(body)}
        if issue not in found:
            return fail(f"body must close #{issue} (for example Closes #{issue})")
    elif milestone:
        if base != integration:
            return fail(f"{head} must target {integration}, not {base}")
    elif head == integration and base.startswith("milestone/"):
        pass
    elif head == integration and base == release:
        pass
    else:
        return fail(f"branch {head!r} does not follow <type>/<n>-<slug> or milestone/<m>-<slug>")
    require_attribution = bool(cfg.get("require_attribution", False))
    last = next((line.strip() for line in reversed(body.splitlines()) if line.strip()), "")
    if require_attribution and not TOOL.search(last):
        return fail("PR body must end with the tool line, e.g. Generated with <tool>")
    print(f"pr-policy: ok ({head} -> {base})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
