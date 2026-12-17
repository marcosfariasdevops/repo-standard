# ADR 0001: Standalone GitHub standard

## Status

Accepted.

## Context

Each repository repeated git workflow rules by hand and depended on external repositories for scripts and skills. The workflow needed formal checks, GitHub branch protection, and one place to evolve both repository enforcement and optional multi-agent workflow skills without coupling consumer repositories at runtime.

## Decision

`repo-standard` is a standalone repository with no runtime dependency on external skill repositories; any reference in docs is explanatory only. It ships two complementary layers:

1. **Managed repository standard (`templates/base/` + `standard.py`)**: a Python standard-library CLI (`new`, `sync`, `check`) that copies managed hooks, CI workflows, check/dev/forge scripts, and `.standard.lock` into consumer repositories. The forge is GitHub (`gh` and GitHub Actions).
2. **Optional companion Agent Skills (`skills/` + `scripts/skills/install.sh`)**: portable skills kept outside `templates/base/` and installed once per user into `~/.agents/skills/` and `~/.claude/skills/`. They are never copied into consumer repositories or tracked in `.standard.lock`, and communicate with consumer repositories strictly through repository-level contracts (`.standard.toml`, `.agent-scopes.toml`, `.agent-delegate/`, hooks, and trailers).

## Consequences

- Consumer repositories stay lean and run checks without cloning `repo-standard` at runtime.
- Changing managed templates requires re-running `sync` in each consumer (`check` fails on drift).
- Companion skills evolve independently of `.standard.lock`, while remaining tested against the repository standard's hooks, review tiers, and policies.
- One forge keeps rulesets, templates, and audits exact; Forgejo and other forges remain out of scope.
