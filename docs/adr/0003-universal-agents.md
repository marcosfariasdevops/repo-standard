# ADR 0003: Universal agent setup and delegation

## Status

Accepted.

## Context

Projects may be operated from Antigravity, OpenCode, Codex, Claude Code, and other agents. Duplicating prompts and workflow rules per tool drifts, while duplicating git workflow, commit authorship, and PR gating inside external skills creates competing sources of truth.

## Decision

1. **Canonical rules and portable roles**: `AGENTS.md` is the canonical rule file (imported by `CLAUDE.md` for Claude Code and read directly by OpenCode, Codex, and Antigravity). Role prompts live in `.agents/roles/*.md` with abstract `tier` hints; `scripts/agents/render.py` generates tool targets configured in `.standard.toml` (`claude`, `codex`, optional `antigravity`) and `--check` fails on drift in CI. This repository enables `antigravity`, while the templates keep it opt-in. Generated Antigravity subagents use `model: flash|inherit|pro` and only the tool names `agy` accepts.
2. **Complementary delegation skill (`skills/delegate/`)**: bounded implementation tasks can be delegated by any orchestrator (Antigravity, OpenCode, Codex, Claude Code, or CLI) to an implementer engine (`opencode`, `codex`, `claude`, or `agy`) under strict file scopes and sandboxes.
3. **Clear split of responsibilities**:
   - `skills/delegate/` owns engine adapters, sandboxing (`bwrap` for OpenCode and agy / Codex permission profile / Claude sandbox settings), check/fix loops, anti-recursion (`DELEGATE_DEPTH`), and `.agent-delegate/` ledger/handoff metrics.
   - `repo-standard` owns branches/worktrees (`scripts/dev/start.sh`), `Refs #n` and `Co-Authored-By:` validation (`scripts/hooks/commit-msg`, `scripts/check/commits.sh`), PR policy (`scripts/dev/pr.sh`), review tiers (`scripts/check/review_tier.py`), and merge gating (`scripts/dev/finish.sh`).
   - `.standard.toml` defines protected branches (`integration_branch`, `release_branch`), `.agent-scopes.toml` defines optional unit scopes, `docs.py` skips `.agent-delegate/`, and `review_tier.py` classifies `.agent-delegate/*` as `light`.

## Consequences

- Adding an orchestrator or implementer engine requires no changes to consumer repositories or `.standard.lock`.
- Git hooks, CI, and branch protection enforce the same invariants whether code is written by a human, a single agent, or a delegated engine.
- Generated agent files are never edited by hand; CI fails on drift.
