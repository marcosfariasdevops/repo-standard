# ADR 0001: Standalone GitHub standard

## Status

Accepted.

## Context

Each repository repeated git workflow rules by hand and depended on other projects for skills and scripts. The workflow needed formal checks, GitHub branch protection and one place to change the standard without coupling repos at runtime.

## Decision

`repo-standard` is a standalone repository. It has no dependency on `claude-dev-skills` or any other project; references in docs are explanatory only. It ships a Python standard-library CLI (`new`, `sync`, `check`), managed files/blocks copied into consumer repositories, and a lock file per consumer. The forge is GitHub. Automation uses `gh` and GitHub Actions.

## Consequences

- A consumer repo can be checked and run without cloning this standard at runtime: managed files and `.standard.lock` live in the consumer.
- Changing the standard requires re-running `sync` in each consumer; `check` fails until the drift is fixed.
- One forge means rulesets, templates and audit can be exact; Forgejo and other forges are out of scope.
