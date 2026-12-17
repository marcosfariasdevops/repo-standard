#!/usr/bin/env python3
"""Checks the review gate for a pull request.

Usage: python3 scripts/dev/review_gate.py --pr <n> [--head <sha>]
Exits 0 only when the current head has an approving verdict at the tier the round needs.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_tier  # noqa: E402


def fail(message: str) -> int:
    print(f"review-gate: {message}")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pr", required=True)
    parser.add_argument("--head")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    cfg = review_tier.load_cfg(root)
    try:
        result = review_tier.compute_pr(args.pr, cfg, root, args.head)
    except RuntimeError as exc:
        return fail(str(exc))
    need = result["review"]
    if need == "skip":
        print(f"review-gate: #{args.pr} needs no review (skip)")
        return 0
    head = result["head"]
    author = result.get("author", "")
    reviews = result.get("reviews", [])
    latest = None
    for review in reviews:
        if (review.get("author") or {}).get("login") == author:
            latest = review
    if latest is None:
        return fail(f"#{args.pr} has no review by its author; run {review_tier.AGENTS.get(need, 'reviewer-standard')} (needs {need})")
    parsed = review_tier.parse_verdict(latest.get("body") or "")
    if parsed is None:
        return fail(f"#{args.pr}: latest review has no valid verdict first line; needs {need} ({review_tier.AGENTS.get(need, '')})")
    verdict, tier, commit = parsed
    if verdict != "approve":
        return fail(f"#{args.pr}: verdict is '{verdict}'; fixes needed before merge")
    if not head.lower().startswith(commit.lower()):
        return fail(f"#{args.pr}: verdict names commit {commit}, not head {head}; review the head again")
    if review_tier.RANKS.get(tier, 0) < review_tier.RANKS.get(need, 0):
        return fail(f"#{args.pr}: approved at tier {tier}, but this round needs {need} ({review_tier.AGENTS.get(need, '')})")
    print(f"review-gate: #{args.pr} approved at {tier} for head {head[:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
