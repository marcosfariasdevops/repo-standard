# Universal agent setup

The standard makes no assumption that a repo is used by one agent.

- `AGENTS.md` is the portable rule file read by Codex, OpenCode, Antigravity and other Agent Skills-compatible tools. It carries the managed workflow and agent blocks.
- `CLAUDE.md` imports `AGENTS.md` (`@AGENTS.md`) and only adds Claude Code specifics.
- Role prompts live in `.agents/roles/*.md`. The prompt body and front matter stay harness- and model-neutral, using only abstract `tier` (`light`, `standard`, `deep`) and `variant:` lines.
- `python3 scripts/agents/render.py --write` maps tiers to tool adapters (with optional `.standard.toml` `[agent_adapters.<target>.<tier>]` overrides) and generates only the targets listed in `.standard.toml` `agents` (default `["claude", "codex"]`; optional `"antigravity"`, enabled in this repository):
  - `.claude/agents/<name>.md` for Claude Code
  - `.codex/agents/<name>.toml` for Codex
  - `.agents/agents/<name>.md` and `.agents/rules/<dir>.md` when `"antigravity"` is enabled (skipping `templates/`)

  Antigravity (`agy` 1.6.1, checked against its subagent and rules docs) discovers custom subagents in `.agents/agents/<name>.md`. Front matter takes `name`, `description`, `tools` (for example `read_file`, `write_file`, `run_command`, `send_message`) and `model` (`inherit`, `flash` or `pro`, not a slug from `agy models`). Tiers map to `flash` (light), `inherit` (standard) and `pro` (deep). A misspelled tool name can hang a subagent, so override `tools` only with names from the docs. Rules in `.agents/rules/*.md` need `trigger: glob` plus `globs`. List the loaded subagents with `agy -p "/agents"` (a bare `agy agents` printed nothing in 1.6.1). With the target enabled, `render.py` also manages one entry, `run_check`, in the workspace MCP config `.agents/mcp_config.json` (stdio `command`/`args`). It starts `skills/delegate/scripts/run_check_mcp.py` against `scripts/check/gate.sh`, and exists only where the repository ships both files. The file belongs to the user: `--write` adds or updates only the `run_check` key (creating the file if absent) and keeps every other key and server; with the target off it removes only that key, and deletes the file only if nothing but an empty `mcpServers` remains. `--check` reports drift only on that entry, and a file that is not valid JSON is left alone. JSON has no comments, so there is no do-not-edit header. The launcher finds the repository root with `git rev-parse --show-toplevel`, so `agy` must start the server with a working directory inside the repository. `agy` 1.6.1 print mode (`-p`) loads this workspace file even in an untrusted folder; the interactive CLI asks to trust the folder, and the Antigravity App blocks repository MCP files in Restricted Mode until trusted. `agy mcp list` reads only the global `~/.gemini/config/mcp_config.json`, so it never shows this server. Delegate's `agy` engine denies `mcp(*)` and binds an empty `{"mcpServers": {}}` over this file inside its sandbox, so `run_check` is not offered there. The standard defines no hooks, so no `hooks.json` is generated. Subagents run shell commands under `commandExecutionPolicy`, default `sandbox`, which on Linux cuts networking, so reviewer subagents cannot reach `gh` by default. This is intended (least privilege): the repository keeps that default and does not grant reviewers network access. Under Antigravity the reviewer writes its verdict to a file and reports the path and the full body, and the orchestrator, which passes the pull request head, base, body, issue body and check states in the reviewer task, posts it with `sh scripts/dev/review.sh <n> --body-file <file>`; the generated reviewer prompt says so. `render.py` leaves the field unset unless `.standard.toml` sets `command_execution_policy` (`off`, `auto`, `eager` or `sandbox`; anything else is rejected) under `[agent_adapters.antigravity.<tier>]`. `templates/base` keeps the default targets (`claude`, `codex`): Antigravity stays opt-in per repository.

  OpenCode reads `AGENTS.md` directly and needs no separate render target. `render.py` also accepts `[agents]` as a table with `targets = [...]`:

  ```toml
  [agents]
  targets = ["claude", "codex"]

  [agent_adapters.claude.deep]
  model = "opus"
  effort = "max"
  ```

`.agents/roles/` is the canonical generic source. Tool-specific generated files live under `.claude/` and `.codex/` (or `.agents/agents/` and `.agents/rules/` only when Antigravity is configured). `render.py --check` runs in CI and fails on drift. Never edit generated files by hand.

## Review roles

`.agents/roles/reviewer-standard.md` yields `reviewer-light`, `reviewer-standard` and `reviewer-deep`. The prompt fixes the verdict line, the findings format and the rule that a verdict only applies to the commit it names.

The generated agents remain portable prompts in every tool; no agent-specific hook is required for the gate. Hooks in `scripts/hooks/` and workflows in `.github/workflows/` enforce the repository rules regardless of which agent or human wrote the change. Agent commits carry `Co-Authored-By: <Model> <noreply@vendor>`; set `require_attribution = true` in `.standard.toml` to require attribution on every commit and PR.

## Adding a role

Add `.agents/roles/<name>.md` with `name`, `description`, `tier` and optional `variant:` lines, then run:

```sh
python3 scripts/agents/render.py --write
```

CI checks that the generated files match the role source.

## Delegation skill

`skills/delegate/` complements `AGENTS.md` and `.agents/roles/` by letting any orchestrator (Antigravity, OpenCode, Codex, Claude Code, or CLI) delegate bounded implementation units to `opencode`, `codex`, or `claude`. It stays outside `templates/base/` and integrates through repository contracts:

- `.standard.toml`: `delegate --commit` reads `integration_branch` and `release_branch` so it never commits directly on protected branches.
- `.agent-scopes.toml`: optional named `write`, `read`, and `check` scopes per module.
- `.agent-delegate/`: committed `ledger.jsonl` and `handoffs/<sha256>.md` (`docs.py` ignores `.agent-delegate/`, and `review_tier.py` classifies `.agent-delegate/*` as `light`).
- `scripts/hooks/commit-msg` and `scripts/check/commits.sh`: automatically inject `Refs #n` on `<type>/<n>-<slug>` branches and validate `Co-Authored-By:` case-insensitively.

See [skill/delegate.md](skill/delegate.md) for the sandbox model and Mermaid flows, and [skills/delegate/README.md](../skills/delegate/README.md) for install and skill entry points.
