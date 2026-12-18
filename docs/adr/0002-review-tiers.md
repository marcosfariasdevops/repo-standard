# ADR 0002: Path-driven review tiers

## Status

Accepted.

## Context

Uniform human review applied the same effort to a typo and a migration; no review let risky changes slip through. Reviewers also need a portable role across Claude Code, Codex and Antigravity.

## Decision

The tier comes from the changed paths: light, standard or deep, with repository overrides in `.standard.toml`. After an approving verdict names a commit and tier, a later round reviews only the delta since that commit, at least light. A verdict names the commit and tier. `.github/workflows/review.yml` checks out the base commit, runs `scripts/check/review_gate.py`, and publishes status `review` on the head. Branch protection requires `check` and `review`; `finish.sh` also verifies the gate before queuing auto-merge. Trusted reviews (PR author or repository collaborators) post a comment review whose first line is parsed by the gate.

## Consequences

- Review depth follows risk without per-change human micromanagement.
- A push invalidates the old verdict; the next round is narrow.
- `skip` is opt-in per repository and off by default.
