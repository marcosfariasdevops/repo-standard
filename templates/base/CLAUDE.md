@AGENTS.md

# Claude Code

The rules above apply to every tool. This file only adds Claude Code specifics.

- Load `AGENTS.md` as the source of truth; do not duplicate its workflow here.
- Agent roles are generated into `.claude/agents/` from `.agents/roles/`. Use the agent the review tier names.
- Hooks in `scripts/hooks/` are enabled by `sh scripts/dev/setup.sh`.
- Reply concisely to the person; write repository artifacts (code, commits, docs, issues, pull requests) in English.
