# ADR 0003: One portable agent source

## Status

Accepted.

## Context

Projects may be edited from Claude Code, Codex, Antigravity and other agents. Duplicating prompts and rule files per tool drifts. Some tools read `AGENTS.md`, Claude Code reads `CLAUDE.md`, and Antigravity needs subagent and glob-rule files.

## Decision

`AGENTS.md` is the canonical rule file. `CLAUDE.md` imports it for Claude Code. Agent roles live in `.agents/roles/*.md` with front matter supporting variants and optional per-tool model/effort hints. `scripts/agents/render.py` generates `.claude/agents/`, `.codex/agents/`, `.agents/agents/` and Antigravity glob rules for nested `AGENTS.md`, and `--check` runs in CI. The workflow gate lives in scripts and GitHub, not in agent-specific hooks, so it holds whichever tool edits the repo.

## Consequences

- Adding a tool means adding a render target, not a second source of truth.
- Generated files are never edited by hand; CI fails on drift.
- Agent-specific hooks are optional conveniences; formal guarantees stay in git hooks, CI and branch protection.
