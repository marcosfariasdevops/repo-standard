# ADR 0003: One portable agent source

## Status

Accepted.

## Context

Projects may be edited from Claude Code, Codex, Antigravity and other agents. Duplicating prompts and rule files per tool drifts. Some tools read `AGENTS.md`, Claude Code reads `CLAUDE.md`, and Antigravity needs subagent and glob-rule files.

## Decision

`AGENTS.md` is the canonical rule file. `CLAUDE.md` imports it for Claude Code. Agent roles live in `.agents/roles/*.md` as harness- and model-neutral prompts using only abstract `tier` hints. `scripts/agents/render.py` maps tiers to tool adapters (with optional `.standard.toml` overrides) and generates only the targets listed in `.standard.toml` `agents` (`.claude/agents/`, `.codex/agents/`, and optional Antigravity `.agents/agents/` and `.agents/rules/`), and `--check` runs in CI. The workflow gate lives in scripts and GitHub, not in agent-specific hooks, so it holds whichever tool or human edits the repo.

## Consequences

- Adding a tool means adding a render target, not a second source of truth.
- Generated files are never edited by hand; CI fails on drift.
- Agent-specific hooks are optional conveniences; formal guarantees stay in git hooks, CI and branch protection.
