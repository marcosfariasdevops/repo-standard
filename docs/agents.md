# Universal agent setup

The standard makes no assumption that a repo is used by one agent.

- `AGENTS.md` is the portable rule file read by Codex, OpenCode, Antigravity and other Agent Skills-compatible tools. It carries the managed workflow and agent blocks.
- `CLAUDE.md` imports `AGENTS.md` (`@AGENTS.md`) and only adds Claude Code specifics.
- Role prompts live in `.agents/roles/*.md`. The prompt body is harness- and model-neutral. Front matter supports a base agent plus `variant:` lines with generic `tier` and optional harness-namespaced hints: `claude_tools`, `claude_model`, `claude_effort`, `codex_effort`, `antigravity_tools` and `antigravity_model`.
- `python3 scripts/agents/render.py --write` generates:
  - `.claude/agents/<name>.md` for Claude Code
  - `.codex/agents/<name>.toml` for Codex
  - `.agents/agents/<name>.md` for Antigravity subagents
  - `.agents/rules/<dir>.md` glob rules for every nested `AGENTS.md`, so Antigravity loads directory rules on edit

`.agents/roles/` is the only generic source. `.agents/agents/` and `.agents/rules/` are generated Antigravity files, not a portable agent format.
- `render.py --check` runs in CI and fails on drift. Never edit generated files by hand.

Nested `AGENTS.md` files are picked up by tools that walk the tree (Codex/OpenCode). Antigravity needs the generated glob rules; Claude Code reads `CLAUDE.md` and generated `.claude/agents` roles. Any other harness or model reads `AGENTS.md` and the plain Markdown body of `.agents/roles/*.md`; it ignores harness-namespaced front matter hints it does not use.

## Review roles

`.agents/roles/reviewer-standard.md` yields `reviewer-light`, `reviewer-standard` and `reviewer-deep`. The prompt fixes the verdict line, the findings format and the rule that a verdict only applies to the commit it names. Models are hints per tool; a reviewer reports the model it actually runs as.

The generated agents remain portable prompts in every tool; no agent-specific hook is required for the gate. Hooks in `scripts/hooks/` and workflows in `.github/workflows/` enforce the repository rules regardless of which agent wrote the change. Every non-merge commit must carry `Co-Authored-By: <model> <noreply@vendor>` naming the model and vendor that wrote it; use the vendor's noreply address (Anthropic uses `Claude Sonnet 5.5 <noreply@anthropic.com>`).

## Adding a role

Add `.agents/roles/<name>.md` with `name`, `description`, optional harness-namespaced hints and variants, then run:

```sh
python3 scripts/agents/render.py --write
```

CI checks that the generated files match the role source.
