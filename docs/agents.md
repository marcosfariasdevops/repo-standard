# Universal agent setup

The standard makes no assumption that a repo is used by one agent.

- `AGENTS.md` is the portable rule file read by Codex, OpenCode, Antigravity and other Agent Skills-compatible tools. It carries the managed workflow and agent blocks.
- `CLAUDE.md` imports `AGENTS.md` (`@AGENTS.md`) and only adds Claude Code specifics.
- Role prompts live in `.agents/roles/*.md`. The prompt body and front matter stay harness- and model-neutral, using only abstract `tier` (`light`, `standard`, `deep`) and `variant:` lines.
- `python3 scripts/agents/render.py --write` maps tiers to tool adapters (with optional `.standard.toml` `[agent_adapters.<target>.<tier>]` overrides) and generates only the targets listed in `.standard.toml` `agents` (default `["claude", "codex"]`; optional `"antigravity"`):
  - `.claude/agents/<name>.md` for Claude Code
  - `.codex/agents/<name>.toml` for Codex
  - `.agents/agents/<name>.md` and `.agents/rules/<dir>.md` when `"antigravity"` is enabled (skipping `templates/`)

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
