#!/usr/bin/env python3
"""repo-standard CLI: create, sync and check repositories that follow the standard.

Standard library only. Commands:
  new <path> --name <name> [--description <text>] [--profile generic]
  sync <repo>
  check <repo>
  profiles
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEMPLATES = ROOT / "templates" / "base"
PROFILES = ROOT / "profiles"
VERSION = "1"
BOUNDARY = re.compile(
    r"<!-- standard:begin ([a-zA-Z0-9_-]+) -->(.*?)<!-- standard:end \1 -->",
    re.DOTALL,
)
LOCK_HEADER = "# repo-standard lock v1"


def fail(message: str, code: int = 1) -> None:
    print(f"standard: {message}", file=sys.stderr)
    raise SystemExit(code)


def sha256(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def valid_name(name: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", name):
        fail(f"name must be lowercase letters, digits, dot, dash or underscore: {name!r}")
    return name


def template_files(profile: str) -> dict[str, Path]:
    pdir = PROFILES / profile
    if not (pdir / "profile.toml").is_file():
        fail(f"unknown profile {profile!r}; run: standard.py profiles")
    files: dict[str, Path] = {}
    for base in (TEMPLATES, pdir):
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.name == "profile.toml":
                continue
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(base).as_posix()
            files[rel] = path
    return files


def toml_str(value: str) -> str:
    return json.dumps(value)


def config_text(
    name: str,
    description: str,
    profile: str,
    integration: str = "dev",
    release: str = "master",
) -> str:
    return (
        f'version = {toml_str(VERSION)}\n'
        f'name = {toml_str(name)}\n'
        f'description = {toml_str(description)}\n'
        'forge = "github"\n'
        f'integration_branch = {toml_str(integration)}\n'
        f'release_branch = {toml_str(release)}\n'
        f'profile = {toml_str(profile)}\n'
        'required_checks = ["check", "review"]\n'
        'merge_method = "merge"\n'
        "auto_merge = true\n"
        "delete_head_branch = true\n"
        "enforce_admins = true\n"
        'agents = ["claude", "codex"]\n'
        "require_attribution = false\n"
        "own = []\n\n"
        "[review]\n"
        "deep = []\n"
        "light = []\n"
        "skip = []\n"
    )


def read_config(repo: Path) -> dict:
    cfg = repo / ".standard.toml"
    if not cfg.is_file():
        fail(f"{repo}: .standard.toml not found; run standard.py new or add one")
    try:
        data = tomllib.loads(cfg.read_text())
    except tomllib.TOMLDecodeError as exc:
        fail(f"{cfg}: invalid TOML: {exc}")
    required = ("version", "name", "forge", "integration_branch", "release_branch", "profile")
    missing = [key for key in required if key not in data]
    if missing:
        fail(f"{cfg}: missing keys: {', '.join(missing)}")
    if data["forge"] != "github":
        fail(f"{cfg}: forge must be github, got {data['forge']!r}")
    if data["version"] != VERSION:
        fail(f"{cfg}: standard version {data['version']!r} != {VERSION!r}; update the standard checkout")
    return data


def values_for(data: dict) -> dict[str, str]:
    return {
        "version": str(data["version"]),
        "name": str(data["name"]),
        "description": str(data.get("description", "")),
        "forge": str(data["forge"]),
        "integration_branch": str(data["integration_branch"]),
        "release_branch": str(data["release_branch"]),
        "profile": str(data["profile"]),
    }


def render(text: str, values: dict[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def blocks_in(text: str) -> list[tuple[str, str, int, int]]:
    out = []
    for match in BOUNDARY.finditer(text):
        out.append((match.group(1), match.group(2), match.start(), match.end()))
    return out


def own_entries(data: dict) -> set[str]:
    own = data.get("own", [])
    if not isinstance(own, list):
        fail(".standard.toml: own must be an array")
    return {str(x) for x in own}


def expected_files(repo: Path, data: dict) -> dict[str, str]:
    values = values_for(data)
    result = {}
    for rel, src in template_files(data["profile"]).items():
        result[rel] = render(src.read_text(), values)
    return result


def desired_block_replacement(target_text: str, rel: str, block: str, content: str) -> str:
    pattern = re.compile(
        rf"<!-- standard:begin {re.escape(block)} -->.*?<!-- standard:end {re.escape(block)} -->",
        re.DOTALL,
    )
    replacement = f"<!-- standard:begin {block} -->{content}<!-- standard:end {block} -->"
    if pattern.search(target_text):
        return pattern.sub(lambda _m: replacement, target_text, count=1)
    return target_text.rstrip() + "\n\n" + replacement + "\n"


def lock_text(repo: Path, data: dict) -> str:
    own = own_entries(data)
    lines = [LOCK_HEADER]
    for rel, expected in sorted(expected_files(repo, data).items()):
        if rel in own:
            continue
        blocks = blocks_in(expected)
        if blocks:
            for block, content, _s, _e in blocks:
                if f"{rel}:{block}" in own:
                    continue
                lines.append(f"block\t{rel}\t{block}\t{sha256(content)}")
        else:
            lines.append(f"file\t{rel}\t{sha256(expected)}")
    return "\n".join(lines) + "\n"


def write_lock(repo: Path, data: dict) -> None:
    (repo / ".standard.lock").write_text(lock_text(repo, data))


def chmod_for(path: Path, rel: str) -> None:
    if rel.startswith("scripts/") or rel.endswith(".sh") or rel.endswith(".py"):
        path.chmod(path.stat().st_mode | 0o111)


def sync_repo(repo: Path, quiet: bool = False) -> list[str]:
    data = read_config(repo)
    own = own_entries(data)
    changed: list[str] = []
    expected_map = expected_files(repo, data)
    for rel in sorted(expected_map):
        if rel in own:
            continue
        expected = expected_map[rel]
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        blocks = blocks_in(expected)
        if blocks:
            if not target.is_file():
                target.write_text(expected)
                chmod_for(target, rel)
                changed.append(f"created {rel}")
                continue
            current = target.read_text()
            updated = current
            for block, content, _s, _e in blocks:
                if f"{rel}:{block}" in own:
                    continue
                updated = desired_block_replacement(updated, rel, block, content)
            if updated != current:
                target.write_text(updated)
                changed.append(f"updated {rel}")
        else:
            current = target.read_text() if target.is_file() else None
            if current != expected:
                target.write_text(expected)
                chmod_for(target, rel)
                changed.append(f"{'created' if current is None else 'updated'} {rel}")
        chmod_for(target, rel)
    write_lock(repo, data)
    render = repo / "scripts/agents/render.py"
    if render.is_file():
        subprocess.run([sys.executable, str(render), "--write"], cwd=repo, check=True)
    if not quiet:
        for item in changed:
            print(item)
        print(f"standard: synced {repo} ({len(changed)} managed changes)")
    return changed


def check_repo(repo: Path) -> int:
    data = read_config(repo)
    own = own_entries(data)
    problems: list[str] = []
    expected = expected_files(repo, data)
    for rel in sorted(expected):
        if rel in own:
            continue
        text = expected[rel]
        target = repo / rel
        if not target.is_file():
            problems.append(f"missing {rel}")
            continue
        current = target.read_text()
        blocks = blocks_in(text)
        if blocks:
            current_blocks = {name: content for name, content, _s, _e in blocks_in(current)}
            for block, content, _s, _e in blocks:
                if f"{rel}:{block}" in own:
                    continue
                if current_blocks.get(block) != content:
                    problems.append(f"block {block} in {rel}")
        elif current != text:
            problems.append(f"changed {rel}")
        if (rel.startswith("scripts/") or rel.endswith(".sh") or rel.endswith(".py")) and not os.access(target, os.X_OK):
            problems.append(f"not executable {rel}")
    lock = repo / ".standard.lock"
    want_lock = lock_text(repo, data)
    if not lock.is_file():
        problems.append("missing .standard.lock")
    elif lock.read_text() != want_lock:
        problems.append("changed .standard.lock")
    render = repo / "scripts/agents/render.py"
    if render.is_file():
        proc = subprocess.run([sys.executable, str(render), "--check"], cwd=repo, capture_output=True, text=True)
        if proc.returncode != 0:
            for line in (proc.stdout + proc.stderr).strip().splitlines():
                problems.append(f"agents: {line}")
    for problem in problems:
        print(problem)
    if problems:
        return 1
    print(f"standard: {repo} matches version {data['version']}")
    return 0


def new_repo(args: argparse.Namespace) -> int:
    repo = Path(args.path).resolve()
    valid_name(args.name)
    if repo.exists():
        entries = [p.name for p in repo.iterdir() if p.name != ".git"]
        if entries:
            fail(f"{repo} is not empty")
    else:
        repo.mkdir(parents=True)
    profile = args.profile
    if not (PROFILES / profile / "profile.toml").is_file():
        fail(f"unknown profile {profile!r}; run: standard.py profiles")
    description = args.description or ""
    (repo / ".standard.toml").write_text(
        config_text(args.name, description, profile, args.integration, args.release)
    )
    data = read_config(repo)
    # copy all templates, including block files that need initial content
    for rel, src in template_files(profile).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render(src.read_text(), values_for(data)))
        chmod_for(target, rel)
    write_lock(repo, data)
    subprocess.run([sys.executable, str(repo / "scripts/agents/render.py"), "--write"], cwd=repo, check=True)
    if not (repo / ".git").exists():
        subprocess.run(["git", "init", "-b", args.integration], cwd=repo, check=True)
    print(f"standard: created {repo} ({args.name}, profile {profile})")
    return 0


def profiles() -> int:
    for pdir in sorted(PROFILES.iterdir()):
        cfg = pdir / "profile.toml"
        if not cfg.is_file():
            continue
        data = tomllib.loads(cfg.read_text())
        print(f"{pdir.name}\t{data.get('description', '')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="standard.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_new = sub.add_parser("new", help="create a repo that follows the standard")
    p_new.add_argument("path")
    p_new.add_argument("--name", required=True)
    p_new.add_argument("--description", default="")
    p_new.add_argument("--profile", default="generic")
    p_new.add_argument("--integration", default="dev")
    p_new.add_argument("--release", default="master")
    p_new.set_defaults(func=new_repo)

    p_sync = sub.add_parser("sync", help="update managed files and blocks in a repo")
    p_sync.add_argument("repo", nargs="?", default=".")
    p_sync.set_defaults(func=lambda a: (sync_repo(Path(a.repo).resolve()), 0)[1])

    p_check = sub.add_parser("check", help="report drift from the standard")
    p_check.add_argument("repo", nargs="?", default=".")
    p_check.set_defaults(func=lambda a: check_repo(Path(a.repo).resolve()))

    p_profiles = sub.add_parser("profiles", help="list available profiles")
    p_profiles.set_defaults(func=lambda _a: profiles())

    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
