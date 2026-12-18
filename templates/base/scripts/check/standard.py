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
SCOPES_FILE = ".agent-scopes.toml"
LEDGER_DIR = ".agent-delegate"


def sha(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


def _clean_scope_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    for suffix in ("/**", "/*"):
        if p.endswith(suffix):
            p = p[: -len(suffix)]
    p = p.strip("/")
    if p in (".", "") or p.startswith("../") or "/../" in "/" + p + "/":
        return ""
    return p


def _inside_scope(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r + "/") for r in roots)


def _validate_scope_path(root: Path, name: str, field: str, raw: str) -> tuple[str | None, str | None]:
    text = raw.strip()
    if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} must be repository-relative"
    if ".." in re.split(r"[\\/]", text):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} must not contain '..'"
    cleaned = _clean_scope_path(raw)
    if not cleaned:
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} must be repository-relative and stay inside it"
    if cleaned == ".git" or cleaned.startswith(".git/"):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} targets protected path .git"
    if cleaned == LEDGER_DIR or cleaned.startswith(LEDGER_DIR + "/"):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} targets protected path {LEDGER_DIR}"
    if not (root / cleaned).exists():
        return cleaned, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} does not exist: {cleaned}"
    return cleaned, None


def validate_agent_scopes(root: Path) -> list[str]:
    """Static errors in .agent-scopes.toml; empty when valid or absent."""
    path = root / SCOPES_FILE
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [f"{SCOPES_FILE}: cannot read: {exc}"]
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return [f"{SCOPES_FILE}: invalid TOML: {exc}"]
    errors: list[str] = []
    unknown_top = sorted(set(data) - {"scope"})
    if unknown_top:
        errors.append(f"{SCOPES_FILE}: unknown top-level keys {unknown_top}")
    if "scope" in data and not isinstance(data["scope"], dict):
        errors.append(f"{SCOPES_FILE}: 'scope' must be a table of named scopes")
        return errors
    scopes = data.get("scope", {})
    for name, spec in scopes.items():
        if not isinstance(spec, dict):
            errors.append(f"{SCOPES_FILE}: scope {name!r} must be a table")
            continue
        unknown = sorted(set(spec) - {"write", "read", "check"})
        if unknown:
            errors.append(f"{SCOPES_FILE}: scope {name!r} has unknown keys {unknown}")
        paths: dict[str, list[str]] = {}
        for field in ("write", "read"):
            valid: list[str] = []
            if field in spec:
                value = spec[field]
                if not isinstance(value, list):
                    errors.append(f"{SCOPES_FILE}: scope {name!r} {field} must be a list of paths")
                else:
                    for item in value:
                        if not isinstance(item, str) or not item.strip():
                            errors.append(
                                f"{SCOPES_FILE}: scope {name!r} {field} entries must be non-empty strings, got {item!r}"
                            )
                        else:
                            valid.append(item)
            paths[field] = valid
        if "check" in spec:
            check = spec["check"]
            if not isinstance(check, str) or not check.strip():
                errors.append(f"{SCOPES_FILE}: scope {name!r} check must be a non-empty string")
        if not paths["write"] and not paths["read"]:
            errors.append(f"{SCOPES_FILE}: scope {name!r} must define at least one write or read path")
        seen: dict[str, set[str]] = {"write": set(), "read": set()}
        cleaned_writes: list[str] = []
        for field in ("write", "read"):
            for raw in paths[field]:
                cleaned, error = _validate_scope_path(root, name, field, raw)
                if error:
                    errors.append(error)
                if cleaned is None:
                    continue
                duplicate = cleaned in seen[field]
                if duplicate:
                    errors.append(f"{SCOPES_FILE}: scope {name!r} has duplicate {field} path {raw!r} ({cleaned})")
                else:
                    seen[field].add(cleaned)
                if field == "write":
                    if not duplicate:
                        cleaned_writes.append(cleaned)
                elif not duplicate and _inside_scope(cleaned, cleaned_writes):
                    errors.append(f"{SCOPES_FILE}: scope {name!r} read path {raw!r} is already covered by write")
    return errors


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
    problems.extend(validate_agent_scopes(root))
    for p in problems:
        print(p)
    if problems:
        print("standard: drift found; run standard.py sync <repo> from the repo-standard checkout", file=sys.stderr)
        return 1
    print(f"standard: matches version {cfg['version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
