#!/usr/bin/env python3
"""File scope for a delegated unit: what it may write, what it may read, and the guard after it.

A scope is a list of write paths and a list of read paths, directories or files relative to
the repository root. Everything tracked outside both is denied when the read block is on.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

SCOPES_FILE = ".agent-scopes.toml"
# why: the ledger is written by the delegate script itself, never by the agent, so the guard ignores it
LEDGER_DIR = ".agent-delegate"
# why: repo-standard checks and workflow commands live in scripts/, which engines must read to run them
TOOLING_DIRS = ("scripts",)

TOOLCHAINS = {
    "gradle": {
        "manifests": ("build.gradle.kts", "build.gradle", "settings.gradle.kts", "settings.gradle"),
        "outputs": ("build", ".gradle", ".kotlin"),
    },
    "node": {"manifests": ("package.json",), "outputs": ("node_modules", "dist")},
    "cargo": {"manifests": ("Cargo.toml",), "outputs": ("target",)},
    "python": {"manifests": ("pyproject.toml", "setup.py"), "outputs": (".venv", "build", "dist")},
}


class Scope:
    def __init__(self, write=(), read=(), name=None, check=None):
        self.write = sorted({clean(p) for p in write if clean(p)})
        self.read = sorted({clean(p) for p in read if clean(p)})
        self.name = name
        self.check = check

    def __bool__(self):
        return bool(self.write or self.read)

    def as_dict(self):
        return {"name": self.name, "write": self.write, "read": self.read}


def clean(path: str) -> str:
    """A repository-relative path without ./, trailing slashes or a trailing /** glob."""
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


def suggest_adjustment(scope, breach_paths) -> dict:
    """Read-only suggestion for widening a scope: shell flags and, when named, TOML.

    Never reads or writes .agent-scopes.toml; the caller must inspect the diff first.
    """
    data = scope.as_dict() if isinstance(scope, Scope) else dict(scope or {})
    breaches = sorted({clean(p) for p in breach_paths or () if clean(p)})
    if not breaches:
        return {"flags": [], "toml": None}
    write = sorted({clean(p) for p in data.get("write") or () if clean(p)} | set(breaches))
    flags = [f"--write {shlex.quote(p)}" for p in write]
    name = data.get("name")
    toml = None
    if name:
        values = ", ".join(json.dumps(p) for p in write)
        toml = f"[scope.{name}]\nwrite = [{values}]"
    return {"flags": flags, "toml": toml}


def repo_root(cwd: str) -> str:
    out = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if out.returncode != 0:
        raise ValueError(f"{cwd} is not inside a git repository")
    return out.stdout.strip()


def git_common_dir(cwd: str) -> str | None:
    """The repository's shared .git directory, or None outside a repository."""
    try:
        out = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    val = out.stdout.strip()
    return os.path.realpath(val) if val else None


def git_entry(cwd: str) -> str | None:
    """The .git file or directory inside cwd, or None if absent."""
    path = os.path.join(cwd, ".git")
    return path if os.path.exists(path) else None


def tracked_files(root: str) -> list[str]:
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, text=True, check=True)
    return [f for f in out.stdout.split("\0") if f]


def load_scopes(root: str) -> dict:
    """The named scopes in .agent-scopes.toml, or {} when the repository has none."""
    path = os.path.join(root, SCOPES_FILE)
    if not os.path.isfile(path):
        return {}
    if tomllib is None:
        raise ValueError(f"{SCOPES_FILE} needs Python 3.11 or later (tomllib)")
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    scopes = data.get("scope", {})
    for name, spec in scopes.items():
        unknown = set(spec) - {"write", "read", "check"}
        if unknown:
            raise ValueError(f"{SCOPES_FILE}: scope {name!r} has unknown keys {sorted(unknown)}")
        if not spec.get("write") and not spec.get("read"):
            raise ValueError(f"{SCOPES_FILE}: scope {name!r} has neither write nor read")
    return scopes


def _validate_scope_path(root: str, name: str, field: str, raw: str) -> tuple[str | None, str | None]:
    text = raw.strip()
    if text.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", text):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} must be repository-relative"
    if ".." in re.split(r"[\\/]", text):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} must not contain '..'"
    cleaned = clean(raw)
    if not cleaned:
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} must be repository-relative and stay inside it"
    if cleaned == ".git" or cleaned.startswith(".git/"):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} targets protected path .git"
    if cleaned == LEDGER_DIR or cleaned.startswith(LEDGER_DIR + "/"):
        return None, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} targets protected path {LEDGER_DIR}"
    if not os.path.exists(os.path.join(root, cleaned)):
        return cleaned, f"{SCOPES_FILE}: scope {name!r} {field} path {raw!r} does not exist: {cleaned}"
    return cleaned, None


def validate_scopes(root: str) -> list[str]:
    """Static errors in .agent-scopes.toml; empty when valid or absent."""
    path = os.path.join(root, SCOPES_FILE)
    if not os.path.isfile(path):
        return []
    if tomllib is None:
        return [f"{SCOPES_FILE} needs Python 3.11 or later (tomllib)"]
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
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
                elif not duplicate and _inside(cleaned, cleaned_writes):
                    errors.append(f"{SCOPES_FILE}: scope {name!r} read path {raw!r} is already covered by write")
    return errors


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--validate", action="store_true", help="validate .agent-scopes.toml")
    parser.add_argument("--cwd", default=".", help="repository root to validate")
    args = parser.parse_args(argv)
    if not args.validate:
        parser.error("--validate is required")
    errors = validate_scopes(os.path.abspath(args.cwd))
    for error in errors:
        print(error, file=sys.stderr)
    return 2 if errors else 0


def resolve_scope(root: str, name=None, write=(), read=()) -> Scope:
    """A Scope from a named entry in .agent-scopes.toml, widened by the inline paths."""
    write, read, check = list(write), list(read), None
    if name:
        scopes = load_scopes(root)
        if name not in scopes:
            known = ", ".join(sorted(scopes)) or f"none ({SCOPES_FILE} missing or empty)"
            raise ValueError(f"no scope {name!r}; known: {known}")
        spec = scopes[name]
        write += spec.get("write", [])
        read += spec.get("read", [])
        check = spec.get("check")
    for p in write + read:
        if not clean(p):
            raise ValueError(f"scope path {p!r} must be relative to the repository root and stay inside it")
    return Scope(write, read, name=name, check=check)


def _inside(path: str, roots: list[str]) -> bool:
    return any(path == r or path.startswith(r + "/") for r in roots)


def _holds(path: str, roots: list[str]) -> bool:
    return any(r.startswith(path + "/") for r in roots)


def outside(files: list[str], allowed: list[str], keep_root_files: bool = True) -> list[str]:
    """The fewest tracked directories and files that cover everything outside allowed."""
    allowed = [a for a in allowed if a]
    dirs, loose = set(), []
    for f in files:
        parts = f.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
        loose.append(f)
    blocked_dirs = {d for d in dirs if not _inside(d, allowed) and not _holds(d, allowed)}
    top = sorted(d for d in blocked_dirs if not any(d.startswith(o + "/") for o in blocked_dirs if o != d))
    result = list(top)
    for f in loose:
        if _inside(f, allowed) or any(f.startswith(d + "/") for d in top):
            continue
        if "/" not in f and keep_root_files:
            continue
        result.append(f)
    return sorted(result)


def toolchain_outputs(root: str, files: list[str]) -> list[str]:
    """Build-output paths that exist now, for every toolchain whose manifest is tracked."""
    found = set()
    for f in files:
        base = os.path.basename(f)
        folder = os.path.dirname(f)
        for spec in TOOLCHAINS.values():
            if base in spec["manifests"]:
                for out in spec["outputs"]:
                    rel = f"{folder}/{out}" if folder else out
                    if os.path.isdir(os.path.join(root, rel)):
                        found.add(rel)
    return sorted(found)


def plan(root: str, scope: Scope, read_block: bool = True, files: list[str] | None = None) -> dict:
    """What the harness must enforce: write paths, denied writes, denied reads, build outputs."""
    files = tracked_files(root) if files is None else files
    outputs = toolchain_outputs(root, files)
    deny_write = outside(files, scope.write + outputs, keep_root_files=False)
    readable = scope.write + scope.read + outputs + list(TOOLING_DIRS)
    deny_read = outside(files, readable) if read_block else []
    return {"write": scope.write, "outputs": outputs, "deny_write": deny_write, "deny_read": deny_read}


def changed_paths(root: str) -> list[str]:
    """Paths the working tree changed, untracked ones included, the ledger excluded."""
    out = subprocess.run(
        ["git", "-C", root, "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=True,
    )
    paths, entries = [], out.stdout.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            i += 1  # why: -z puts a rename's old path in the next entry; the new path is what counts
        if not _inside(path, [LEDGER_DIR]):
            paths.append(path)
    return sorted(set(paths))


def _fingerprint(root: str, rel: str) -> str | None:
    path = os.path.join(root, rel)
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def snapshot(root: str) -> dict[str, str | None]:
    """The working tree's uncommitted paths and their content, taken before a run."""
    return {p: _fingerprint(root, p) for p in changed_paths(root)}


def run_changed(root: str, before=None) -> list[str]:
    """Paths the run changed; paths uncommitted beforehand count only if modified again."""
    before = before or {}
    changed = [p for p in changed_paths(root) if p not in before or before[p] != _fingerprint(root, p)]
    changed += [p for p in before if p not in changed and before[p] != _fingerprint(root, p)]
    return sorted(set(changed))


def guard(root: str, scope: Scope, before=None) -> list[str]:
    """Paths the run changed outside the write scope; empty when the unit kept to it."""
    return [p for p in run_changed(root, before) if not (scope.write and _inside(p, scope.write))]


if __name__ == "__main__":
    raise SystemExit(main())
