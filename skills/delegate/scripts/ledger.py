#!/usr/bin/env python3
"""The delegation ledger: one line per delegated run, kept in the repository it ran in.

.agent-delegate/ledger.jsonl holds what ran (harness, model, effort, scope, read block, base
commit, handoff hash) and what it cost (tokens, cost when the harness reports it, time, tool
calls) with the guard's and the check's verdicts, and its size (handoff chars vs written lines/chars).
.agent-delegate/handoffs/<sha256>.md keeps the handoff for --replay and compare.
.agent-delegate/runs/<id>/ keeps local artifacts (gitignored).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile

DIR = ".agent-delegate"
ARTIFACTS = {"diff": "diff.patch", "log": "events.jsonl", "check": "check.log", "report": "report.md"}


def ledger_path(root: str, env=None) -> str:
    env = os.environ if env is None else env
    return env.get("AGENT_DELEGATE_LEDGER") or os.path.join(root, DIR, "ledger.jsonl")


def run_dir(root: str, entry_id: str) -> str:
    return os.path.join(root, DIR, "runs", entry_id)


def ignore_runs(root: str) -> None:
    """Keep run artifacts out of git: .agent-delegate/.gitignore lists runs/ (handoffs/ is kept)."""
    path = os.path.join(root, DIR, ".gitignore")
    lines = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    if "runs/" not in lines:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("runs/\n")


def save_artifact(root: str, entry_id: str, name: str, text: str) -> str:
    """Write one artifact of a run and return its path relative to root."""
    ignore_runs(root)
    path = os.path.join(run_dir(root, entry_id), name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return os.path.relpath(path, root)


def handoff_path(root: str, digest_hex: str) -> str:
    return os.path.join(root, DIR, "handoffs", f"{digest_hex}.md")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def save_handoff(root: str, text: str) -> str:
    d = digest(text)
    path = handoff_path(root, d)
    if not os.path.isfile(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    return d


def load_handoff(root: str, d: str) -> str:
    path = handoff_path(root, d)
    if not os.path.isfile(path):
        raise ValueError(f"handoff {d[:12]} was not kept (run with --no-handoff?): {path} is missing")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def head(root: str) -> str | None:
    out = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True)
    return out.stdout.strip() or None


def new_entry(harness, tier, spec, *, read_only, base, handoff, scope, read_block, check, replay_of=None) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc)
    return {
        "id": now.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(2),
        "at": now.isoformat(timespec="seconds"),
        "harness": harness,
        "tier": tier,
        "model": spec["model"],
        "effort": spec.get("effort"),
        "transport": spec.get("transport") or "cli",
        "read_only": read_only,
        "base": base,
        "handoff": handoff,
        "scope": scope.as_dict() if scope else None,
        "read_block": bool(scope) and read_block,
        "check": check,
        "replay_of": replay_of,
        "result": {},
        "guard": [],
        "check_passed": None,
    }


def written(root: str, paths: list[str]) -> dict[str, int]:
    """Lines and characters the working tree adds and removes in paths, against HEAD."""
    added = removed = chars = 0
    if not paths:
        return {"lines_added": 0, "lines_removed": 0, "chars_added": 0}
    tracked = subprocess.run(
        ["git", "-C", root, "ls-files", "-z", "--", *paths], capture_output=True, text=True
    ).stdout.split("\0")
    tracked = [p for p in tracked if p]
    if tracked:
        out = subprocess.run(
            ["git", "-C", root, "diff", "--no-color", "--no-ext-diff", "-U0", "HEAD", "--", *tracked],
            capture_output=True,
            text=True,
            errors="replace",
        ).stdout
        for line in out.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
                chars += len(line) - 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
    for rel in set(paths) - set(tracked):
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
        except (UnicodeDecodeError, OSError):
            continue
        added += len(text.splitlines())
        chars += len(text) - text.count("\n")
    return {"lines_added": added, "lines_removed": removed, "chars_added": chars}


def leverage(entry: dict) -> float | None:
    """Characters of code written per character of handoff, or None when either is unknown."""
    size = entry.get("size") or {}
    if not size.get("handoff_chars") or "chars_added" not in size:
        return None
    return size["chars_added"] / size["handoff_chars"]


def record(root: str, entry: dict, env=None) -> str:
    path = ledger_path(root, env)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return path


def entries(root: str, env=None) -> list[dict]:
    path = ledger_path(root, env)
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def find(root: str, ref: str, env=None) -> dict | None:
    """The entry with this id, or None."""
    return next((e for e in entries(root, env) if e["id"] == ref), None)


def same_task(root: str, ref: str, env=None) -> list[dict]:
    """Every run of the handoff that ref names: an entry id or a handoff hash prefix."""
    all_entries = entries(root, env)
    hit = next((e for e in all_entries if e["id"] == ref), None)
    prefix = hit["handoff"] if hit else ref
    if not prefix:
        return []
    return [e for e in all_entries if e.get("handoff") and e["handoff"].startswith(prefix)]


def local_files(root: str) -> list[str]:
    """Ignored files at the top level (local.properties, .env.local): a fresh worktree lacks them."""
    out = subprocess.run(
        ["git", "-C", root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory"],
        capture_output=True,
        text=True,
    )
    return [f for f in out.stdout.splitlines() if "/" not in f and os.path.isfile(os.path.join(root, f))]


@contextlib.contextmanager
def worktree_at(root: str, base: str, setup: str | None = None):
    """A temporary detached worktree at base, with top-level local files copied, removed afterwards."""
    path = tempfile.mkdtemp(prefix="delegate-replay-")
    os.rmdir(path)
    subprocess.run(["git", "-C", root, "worktree", "add", "-q", "--detach", path, base], check=True)
    try:
        for name in local_files(root):
            shutil.copy2(os.path.join(root, name), os.path.join(path, name))
        if setup and subprocess.run(setup, shell=True, cwd=path).returncode != 0:
            raise ValueError(f"replay setup failed: {setup}")
        yield path
    finally:
        subprocess.run(["git", "-C", root, "worktree", "remove", "--force", path], capture_output=True)
        shutil.rmtree(path, ignore_errors=True)


COLUMNS = [
    ("id", 20),
    ("harness", 8),
    ("model", 24),
    ("effort", 6),
    ("block", 5),
    ("secs", 6),
    ("input", 9),
    ("cached", 9),
    ("output", 7),
    ("cost", 7),
    ("tools", 5),
    ("lines", 9),
    ("lever", 6),
    ("check", 5),
    ("guard", 5),
    ("tries", 5),
    ("status", 12),
]


def status(e: dict) -> str:
    """The run's outcome; older entries without status fall back to verdicts."""
    if e.get("status"):
        return e["status"]
    if (e.get("result") or {}).get("exit"):
        return "engine_error"
    if e.get("guard"):
        return "scope_breach"
    return {True: "passed", False: "check_failed", None: "unchecked"}[e.get("check_passed")]


OK = {"passed", "unchecked"}


def row(e: dict) -> str:
    r = e.get("result") or {}
    cost = r.get("cost_usd")
    check = {True: "pass", False: "fail", None: "-"}[e.get("check_passed")]
    size, lever = e.get("size") or {}, leverage(e)
    lines = f"+{size['lines_added']}/-{size['lines_removed']}" if "lines_added" in size else "-"
    values = [
        e["id"],
        e["harness"],
        e["model"],
        e.get("effort") or "-",
        "on" if e.get("read_block") else "off",
        r.get("secs", "-"),
        r.get("input_tokens", "-"),
        r.get("cached_tokens", "-"),
        r.get("output_tokens", "-"),
        "-" if cost is None else f"{cost:.3f}",
        r.get("tool_calls", "-"),
        lines,
        "-" if lever is None else f"{lever:.1f}x",
        check,
        len(e.get("guard") or []),
        e.get("attempts", 1),
        status(e),
    ]
    return "  ".join(str(v).ljust(w) for v, (_, w) in zip(values, COLUMNS))


def stats(rows: list[dict]) -> list[dict]:
    """Per engine, model and tier: units, passes, first-try passes, attempts."""
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for e in rows:
        groups.setdefault((e["harness"], e["model"], e["tier"]), []).append(e)
    out = []
    for (harness, model, tier), es in sorted(groups.items()):
        ok = [e for e in es if status(e) in OK]
        first = [e for e in ok if e.get("attempts", 1) == 1]
        levers = sorted(v for v in (leverage(e) for e in es) if v is not None)
        tokens = [
            (e.get("result") or {}).get("input_tokens", 0) + (e.get("result") or {}).get("output_tokens", 0)
            for e in es
        ]
        out.append(
            {
                "harness": harness,
                "model": model,
                "tier": tier,
                "units": len(es),
                "passed": len(ok),
                "first_try": len(first),
                "needs_orchestrator": len(es) - len(ok),
                "attempts": round(sum(e.get("attempts", 1) for e in es) / len(es), 2),
                "secs": round(sum((e.get("result") or {}).get("secs", 0) for e in es) / len(es), 1),
                "tokens": round(sum(tokens) / len(es)),
                "lever": round(levers[len(levers) // 2], 1) if levers else None,
            }
        )
    return out


STAT_COLUMNS = [
    ("harness", 8),
    ("model", 34),
    ("tier", 6),
    ("units", 5),
    ("passed", 6),
    ("first_try", 9),
    ("needs_orchestrator", 18),
    ("attempts", 8),
    ("secs", 7),
    ("tokens", 9),
    ("lever", 6),
]


def stats_table(rows: list[dict]) -> str:
    out = ["  ".join(name.ljust(w) for name, w in STAT_COLUMNS)]
    out += ["  ".join(str("-" if r[name] is None else r[name]).ljust(w) for name, w in STAT_COLUMNS) for r in rows]
    return "\n".join(out)


def table(rows: list[dict]) -> str:
    out = ["  ".join(name.ljust(w) for name, w in COLUMNS)]
    out += [row(e) for e in rows]
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--cwd", default=os.getcwd())
    sub = p.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--last", type=int, default=20)
    show = sub.add_parser("show")
    show.add_argument("id")
    part = show.add_mutually_exclusive_group()
    for name in ARTIFACTS:
        part.add_argument(
            f"--{name}",
            dest="part",
            action="store_const",
            const=name,
            help=f"print the run's {ARTIFACTS[name]} instead of its entry",
        )
    sub.add_parser("compare").add_argument("ref", help="an entry id or a handoff hash prefix")
    sub.add_parser("stats", help="per engine, model and tier: units, passes, first-try passes, attempts")
    a = p.parse_args(argv)
    out = subprocess.run(["git", "-C", a.cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = out.stdout.strip() or a.cwd
    if a.cmd == "list":
        print(table(entries(root)[-a.last :]))
    elif a.cmd == "show":
        e = find(root, a.id)
        if not e:
            print(f"no entry {a.id}", file=sys.stderr)
            return 1
        if a.part:
            path = os.path.join(run_dir(root, a.id), ARTIFACTS[a.part])
            if not os.path.isfile(path):
                print(f"no {a.part} kept for {a.id}: {os.path.relpath(path, root)} is missing", file=sys.stderr)
                return 1
            with open(path, encoding="utf-8", errors="replace") as fh:
                sys.stdout.write(fh.read())
            return 0
        print(json.dumps(e, indent=2, sort_keys=True))
    elif a.cmd == "stats":
        print(stats_table(stats(entries(root))))
    else:
        rows = same_task(root, a.ref)
        if not rows:
            print(f"no runs for {a.ref}", file=sys.stderr)
            return 1
        print(f"handoff {rows[0]['handoff'][:12]}: {len(rows)} run(s)")
        print(table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
