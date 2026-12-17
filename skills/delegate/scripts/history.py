#!/usr/bin/env python3
"""What happened to delegated work after it landed, read from git history and the ledger.

A delegated commit carries an AI-Delegation-ID trailer (delegate.py --commit, or --trailers for a commit
made by hand). Rework is confirmed when a later commit reverts one ("This reverts commit <sha>") or names
it in a Fixes-Delegation: <id> trailer (delegate.py --fixes <id>). It is only suspected when a later fix
commit touches a file the delegated commit changed.

    history.py stats [--rev <range>]    per model and tier: units, passes, first-try, rework, tokens, cost
    history.py show <delegation id>     the commits of one delegation and what came after them
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ledger  # noqa: E402

REVERT = re.compile(r"This reverts commit ([0-9a-f]{7,40})")
FIX_TYPE = re.compile(r"^(fix|revert)(\(.+\))?!?:", re.IGNORECASE)


def trailer_values(message: str, key: str) -> list[str]:
    return [m.strip() for m in re.findall(rf"^{re.escape(key)}:\s*(.+)$", message, re.MULTILINE | re.IGNORECASE)]


def commits(root: str, rev: str = "HEAD") -> list[dict]:
    """Commits oldest first: sha, subject, message and the files each changed."""
    out = subprocess.run(
        ["git", "-C", root, "log", "--reverse", "--format=%x1e%H%x00%B%x00", "--name-only", rev],
        capture_output=True,
        text=True,
        errors="replace",
    ).stdout
    found = []
    for chunk in out.split("\x1e")[1:]:
        sha, message, files = (chunk.split("\x00") + ["", ""])[:3]
        found.append(
            {
                "sha": sha,
                "subject": message.strip().splitlines()[0] if message.strip() else "",
                "message": message,
                "files": [f for f in files.split("\n") if f.strip()],
            }
        )
    return found


def rework(history: list[dict]) -> dict[str, dict]:
    """Per delegation id: its commits, and the reverts, declared fixes and suspected fixes that followed."""
    by_id: dict[str, dict] = {}
    sha_to_id: dict[str, str] = {}
    for i, c in enumerate(history):
        for did in trailer_values(c["message"], "AI-Delegation-ID"):
            d = by_id.setdefault(
                did,
                {"commits": [], "reverts": [], "fixes": [], "suspects": [], "files": set(), "first": i},
            )
            d["commits"].append(c["sha"])
            d["files"].update(c["files"])
            sha_to_id[c["sha"]] = did
    for i, c in enumerate(history):
        reverted = REVERT.findall(c["message"])
        for sha in reverted:
            did = next((sha_to_id[s] for s in sha_to_id if s.startswith(sha)), None)
            if did:
                by_id[did]["reverts"].append(c["sha"])
        declared = trailer_values(c["message"], "Fixes-Delegation")
        for did in declared:
            if did in by_id:
                by_id[did]["fixes"].append(c["sha"])
        if reverted or declared or not FIX_TYPE.match(c["subject"]):
            continue
        own = set(trailer_values(c["message"], "AI-Delegation-ID"))
        for did, d in by_id.items():
            if did not in own and d["first"] < i and d["files"] & set(c["files"]):
                d["suspects"].append(c["sha"])
    return by_id


def stats(entries: list[dict], by_id: dict[str, dict]) -> list[dict]:
    """Per model and tier, joined from the ledger (runs) and git (what happened after the commit)."""
    groups: dict[tuple[str, str, str], list[dict]] = {}
    for e in entries:
        model = (e.get("models") or [e["model"]])[-1]
        groups.setdefault((e["harness"], model, e["tier"]), []).append(e)
    rows = []
    for (harness, model, tier), es in sorted(groups.items()):
        ok = [e for e in es if ledger.status(e) in ledger.OK]
        landed = [e for e in es if e["id"] in by_id]
        costs = [(e.get("result") or {}).get("cost_usd") for e in es]
        known = [c for c in costs if c is not None]
        rows.append(
            {
                "harness": harness,
                "model": model,
                "tier": tier,
                "units": len(es),
                "passed": len(ok),
                "first_try": sum(1 for e in ok if e.get("attempts", 1) == 1),
                "needs_orchestrator": len(es) - len(ok),
                "landed": len(landed),
                "reverted": sum(1 for e in landed if by_id[e["id"]]["reverts"]),
                "fixed": sum(1 for e in landed if by_id[e["id"]]["fixes"]),
                "suspected": sum(
                    1
                    for e in landed
                    if by_id[e["id"]]["suspects"] and not by_id[e["id"]]["fixes"] and not by_id[e["id"]]["reverts"]
                ),
                "tokens_per_pass": round(
                    sum(
                        (e.get("result") or {}).get("input_tokens", 0)
                        + (e.get("result") or {}).get("output_tokens", 0)
                        for e in es
                    )
                    / len(ok)
                )
                if ok
                else None,
                "cost_per_pass": round(sum(known) / len(ok), 4) if ok and len(known) == len(costs) else None,
            }
        )
    return rows


COLUMNS = [
    ("harness", 8),
    ("model", 34),
    ("tier", 6),
    ("units", 5),
    ("passed", 6),
    ("first_try", 9),
    ("needs_orchestrator", 18),
    ("landed", 6),
    ("reverted", 8),
    ("fixed", 5),
    ("suspected", 9),
    ("tokens_per_pass", 15),
    ("cost_per_pass", 13),
]


def table(rows: list[dict]) -> str:
    out = ["  ".join(n.ljust(w) for n, w in COLUMNS)]
    out += ["  ".join(str("-" if r[n] is None else r[n]).ljust(w) for n, w in COLUMNS) for r in rows]
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--cwd", default=os.getcwd())
    sub = p.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("stats")
    st.add_argument("--rev", default="HEAD", help="the history to read (default HEAD)")
    sh = sub.add_parser("show")
    sh.add_argument("id")
    sh.add_argument("--rev", default="HEAD")
    a = p.parse_args(argv)
    out = subprocess.run(["git", "-C", a.cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    root = out.stdout.strip() or a.cwd
    by_id = rework(commits(root, a.rev))
    if a.cmd == "stats":
        print(table(stats(ledger.entries(root), by_id)))
        return 0
    entry = ledger.find(root, a.id)
    if not entry and a.id not in by_id:
        print(f"no delegation {a.id}", file=sys.stderr)
        return 1
    d = by_id.get(a.id) or {"commits": [], "reverts": [], "fixes": [], "suspects": []}
    if entry:
        print(
            f"{entry['id']}  {entry['harness']} {entry['model']}  tier {entry['tier']}  {ledger.status(entry)}"
        )
    for label in ("commits", "reverts", "fixes", "suspects"):
        if d[label]:
            print(f"{label}: " + " ".join(s[:10] for s in d[label]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
