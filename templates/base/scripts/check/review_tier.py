#!/usr/bin/env python3
"""Chooses the review tier of a change from the paths it touches.

Usage:
  python3 scripts/check/review_tier.py --pr <n> [--head <sha>] [--no-label]
  python3 scripts/check/review_tier.py --files <path>...
  python3 scripts/check/review_tier.py <git range>
  python3 scripts/check/review_tier.py -   (unified diff on stdin)

Output: tier=, agent=, reason=, review= and since= when a later round is needed.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

RANKS = {"skip": 0, "light": 1, "standard": 2, "deep": 3}
AGENTS = {"light": "reviewer-light", "standard": "reviewer-standard", "deep": "reviewer-deep", "skip": ""}
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
DEFAULT_DEEP = [
    ".github/workflows/*",
    ".github/actions/*",
    "scripts/check/*",
    "scripts/hooks/*",
    "scripts/forge/*",
    "scripts/dev/*",
    "scripts/lib/*",
    "scripts/agents/*",
    "scripts/release/*",
    "scripts/ci/*",
    ".agents/roles/*",
    ".agents/rules/*",
    ".agents/agents/*",
    ".claude/agents/*",
    ".claude/settings.json",
    ".claude/hooks/*",
    ".codex/agents/*",
    ".codex/hooks.json",
    ".standard.toml",
    ".standard.lock",
    "*secret*",
    "auth/*",
    "*/auth/*",
    "auth.*",
    "*/auth.*",
    "*_auth*",
    "*auth_*",
    "*-auth*",
    "*auth-*",
    "oauth/*",
    "*/oauth/*",
    "oauth.*",
    "*/oauth.*",
    "*_oauth*",
    "*oauth_*",
    "*-oauth*",
    "*oauth-*",
    "*authn*",
    "*authz*",
    "*permission*",
    "*migration*",
    "*.sql",
    "*schema*",
    "*credential*",
    ".env*",
    "*.pem",
    "*.key",
    "Dockerfile*",
    "Containerfile*",
    "*.Containerfile",
    "build.gradle*",
    "settings.gradle*",
    "gradle/*",
    "Cargo.toml",
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.mod",
    "go.sum",
    "pyproject.toml",
    "requirements*.txt",
    "flake.nix",
    "packaging/*",
]
DEFAULT_LIGHT = [
    "*.md",
    "docs/*",
    "README*",
    "LICENSE*",
    "AGENTS.md",
    "CLAUDE.md",
    "tests/*",
    "test/*",
    "*/tests/*",
    "*_test.*",
    "test_*",
    "*.test.*",
    "*.spec.*",
    ".github/ISSUE_TEMPLATE/*",
    ".github/pull_request_template.md",
    ".gitignore",
    ".editorconfig",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
    "CHANGELOG*",
    "fixtures/*",
    ".agent-delegate/*",
]
VERDICT_RE = re.compile(
    r"^Verdict:\s*(approve|request changes)\b.*?\btier\s+(skip|light|standard|deep)\b.*?\bcommit\s+([0-9a-f]{7,40})\b",
    re.IGNORECASE,
)


def run_gh(*args: str, check: bool = True) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"gh {' '.join(args)} failed")
    return proc.stdout


def load_cfg(root: Path) -> dict:
    cfg = root / ".standard.toml"
    if not cfg.is_file():
        return {}
    return tomllib.loads(cfg.read_text())


def patterns(cfg: dict, kind: str) -> list[str]:
    review = cfg.get("review", {})
    value = review.get(kind, []) if isinstance(review, dict) else []
    return [str(x) for x in value] if isinstance(value, list) else []


def matches(path: str, pats: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, pat) or fnmatch.fnmatchcase("/" + path, pat) for pat in pats)


def tier_one(path: str, deep: list[str], light: list[str], skip: list[str]) -> tuple[str, str]:
    if matches(path, deep):
        return "deep", "deep path"
    if matches(path, light):
        return "light", "light path"
    if matches(path, skip):
        return "skip", "skip path"
    return "standard", "code path"


def classify(paths: list[str], cfg: dict) -> dict:
    deep = DEFAULT_DEEP + patterns(cfg, "deep")
    light = DEFAULT_LIGHT + patterns(cfg, "light")
    skip = patterns(cfg, "skip")
    tier = "skip"
    reason = "no files"
    reason_path = ""
    if not paths:
        return {"tier": "standard", "reason": "unreadable or empty diff", "reason_path": "", "files": []}
    for path in paths:
        t, why = tier_one(path, deep, light, skip)
        if RANKS[t] > RANKS[tier] or tier == "skip" and t != "skip":
            tier, reason, reason_path = t, why, path
        elif RANKS[t] == RANKS[tier] and RANKS[t] > 0 and not reason_path:
            reason_path = path
    if tier == "skip" and not skip:
        tier, reason = "light", "low-risk path"
    return {"tier": tier, "reason": reason, "reason_path": reason_path, "files": paths}


def paths_from_diff(diff: str) -> list[str]:
    paths: set[str] = set()
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            parts = line.split()
            if len(parts) >= 4:
                for token in (parts[2], parts[3]):
                    if token.startswith(("a/", "b/")):
                        paths.add(token[2:])
    return sorted(paths)


def parse_verdict(body: str) -> tuple[str, str, str] | None:
    first = next((line.strip() for line in body.splitlines() if line.strip()), "")
    match = VERDICT_RE.search(first)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).lower(), match.group(3).lower()


def is_trusted_reviewer(review: dict, pr_author: str) -> bool:
    login = (review.get("author") or {}).get("login")
    assoc = review.get("authorAssociation")
    return bool((pr_author and login == pr_author) or assoc in TRUSTED_ASSOCIATIONS)


def compute_files(files: list[str], cfg: dict) -> dict:
    result = classify(files, cfg)
    result["agent"] = AGENTS[result["tier"]]
    result["review"] = result["tier"]
    result["since"] = ""
    return result


def compute_pr(n: str, cfg: dict, root: Path, head: str | None = None) -> dict:
    info = json.loads(
        run_gh("pr", "view", n, "--json", "baseRefName,headRefOid,author,reviews,labels")
    )
    head_sha = head or info["headRefOid"]
    files_out = run_gh("api", f"repos/{{owner}}/{{repo}}/pulls/{n}/files", "--paginate", "--jq", ".[].filename")
    files = [line for line in files_out.splitlines() if line.strip()]
    result = compute_files(files, cfg)
    author = (info.get("author") or {}).get("login", "")
    base_rank = RANKS[result["tier"]]
    previous = None
    for review in info.get("reviews", []):
        if not is_trusted_reviewer(review, author):
            continue
        body = review.get("body") or ""
        parsed = parse_verdict(body)
        if parsed:
            verdict, vtier, commit = parsed
            if verdict == "approve" and RANKS.get(vtier, 0) >= base_rank:
                previous = (verdict, vtier, commit)
    if previous and result["tier"] != "skip":
        commit = previous[2]
        try:
            cmp_out = run_gh(
                "api",
                f"repos/{{owner}}/{{repo}}/compare/{commit}...{head_sha}",
                "--jq",
                ".files[].filename",
            )
            delta = [line for line in cmp_out.splitlines() if line.strip()]
            delta_result = compute_files(delta, cfg)
            need = delta_result["tier"]
            if need == "skip":
                need = "light"
            if RANKS[need] > base_rank:
                need = result["tier"]
            if RANKS[need] < 1:
                need = "light"
            result["review"] = need
            result["agent"] = AGENTS[need]
            result["since"] = commit
        except RuntimeError:
            pass
    labels = [lbl.get("name", "") for lbl in info.get("labels", []) if lbl.get("name")]
    result.update(
        {
            "head": head_sha,
            "base": info.get("baseRefName", ""),
            "author": author,
            "reviews": info.get("reviews", []),
            "labels": labels,
        }
    )
    return result


def emit(result: dict, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    print(f"tier={result['tier']}")
    print(f"agent={result['agent']}")
    why = result["reason"]
    if result.get("reason_path"):
        why = f"{result['reason_path']}: {why}"
    print(f"reason={why}")
    print(f"review={result['review']}")
    if result.get("since"):
        print(f"since={result['since']}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pr")
    parser.add_argument("--head")
    parser.add_argument("--files", nargs="+")
    parser.add_argument("--no-label", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("source", nargs="?")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    cfg = load_cfg(root)
    if args.files is not None:
        result = compute_files(args.files, cfg)
        emit(result, args.json)
        return 0
    if args.pr:
        try:
            result = compute_pr(args.pr, cfg, root, args.head)
        except RuntimeError as exc:
            print(f"review_tier: {exc}", file=sys.stderr)
            return 2
        if not args.no_label and result["tier"]:
            want_label = f"review:{result['tier']}"
            existing_labels = set(result.get("labels", []))
            cmd = ["gh", "pr", "edit", args.pr]
            for existing in sorted(existing_labels):
                if existing.startswith("review:") and existing != want_label:
                    cmd.extend(["--remove-label", existing])
            if want_label not in existing_labels:
                cmd.extend(["--add-label", want_label])
            if len(cmd) > 4:
                subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        emit(result, args.json)
        return 0
    if args.source == "-":
        files = paths_from_diff(sys.stdin.read())
        result = compute_files(files, cfg)
        emit(result, args.json)
        return 0
    if args.source:
        proc = subprocess.run(["git", "diff", "--name-only", args.source], capture_output=True, text=True)
        if proc.returncode != 0:
            print(f"review_tier: {proc.stderr.strip()}", file=sys.stderr)
            return 2
        files = [line for line in proc.stdout.splitlines() if line.strip()]
        result = compute_files(files, cfg)
        emit(result, args.json)
        return 0
    parser.error("pass --pr <n>, --files <path>..., a git range or -")


if __name__ == "__main__":
    raise SystemExit(main())
