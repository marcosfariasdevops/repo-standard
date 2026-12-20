# delegate

Universal, orchestrator-neutral delegation skill for `repo-standard` and any Git repository. An orchestrator (Antigravity, OpenCode, Codex, Claude Code, or a developer on the CLI) plans and reviews while an implementer engine (`opencode`, `codex`, `claude`, or `agy`) explores, edits within a strict file scope, runs checks, fixes its own failures, and leaves clean commits on a feature branch.

See [SKILL.md](SKILL.md) for the agent workflow, [references/engines.md](references/engines.md) for engines/tiers/scopes, and [references/running.md](references/running.md) for CLI flags, batches, and jobs.

## Requirements

- Python 3.11 or later (standard library only).
- Git.
- At least one engine CLI on `PATH`:
  - **OpenCode** (`opencode` + `bwrap` bubblewrap on Linux, default engine).
  - **Codex** (`codex` CLI, logged in).
  - **Claude Code** (`claude` CLI, logged in, plus `bwrap` and `socat` on Linux for Claude's sandbox).
  - **Antigravity CLI** (`agy` + `bwrap`; sign in once with `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1 agy login` so the sandboxed run finds a file token; it is stored as a plain file inside `~/.gemini/antigravity-cli`, never mounted itself: each run copies it into the sandbox's tmpfs state dir, where the engine's commands can still read it, and discards that copy after the run; running host agy without `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` can drop the file token, so set it in your shell profile). With a host routing profile active, run it with `--plan agy`.

## Install

From a clone of `repo-standard`:

```sh
sh scripts/skills/install.sh
```

This symlinks `skills/delegate` into `~/.agents/skills/delegate` (Antigravity, OpenCode, Codex, and Agent Skills readers) and `~/.claude/skills/delegate` (Claude Code). Set `AGENTS_HOME` or `CLAUDE_HOME` to override target directories.

## Quick check

```sh
python3 skills/delegate/scripts/delegate.py --show-tiers
python3 skills/delegate/scripts/delegate.py --show-models   # OpenCode free models
```

Optional routing profiles live in `~/.config/delegate/routing.toml` (copied from [templates/routing.toml](templates/routing.toml)).

## Measuring

```sh
python3 skills/delegate/scripts/ledger.py list
python3 skills/delegate/scripts/ledger.py stats
python3 skills/delegate/scripts/ledger.py show <id> --diff
python3 skills/delegate/scripts/history.py stats
```

## Integration with `repo-standard`

`delegate` stays outside `templates/base/`, so consumer repositories do not copy delegation scripts or track them in `.standard.lock`. Instead, both communicate via repository conventions:

- `.standard.toml`: `delegate --commit` reads `integration_branch` and `release_branch` to prevent direct commits on protected branches.
- Git hooks (`scripts/hooks/commit-msg` and `scripts/check/commits.sh`): automatically add `Refs #n` and accept `Co-Authored-By:` trailers case-insensitively.
- `scripts/check/docs.py`: skips `.agent-delegate/` so committed handoffs never trigger broken-link failures.
- `scripts/check/review_tier.py`: classifies `.agent-delegate/*` as `light`.
- `.agent-scopes.toml`: optional named scopes (`write`, `read`, `check`) per module.
