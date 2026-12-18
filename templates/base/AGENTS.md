# AGENTS.md

Shared instructions for every coding agent in this repository.

<!-- standard:begin workflow -->
## Workflow

- Forge: GitHub (`gh`). Integration branch: `{{integration_branch}}`; release branch: `{{release_branch}}`.
- Run a complete request end-to-end without pausing for manual approval at each step; ask only when ambiguous, destructive, or outside scope. Wait for an explicit release request before merging `{{integration_branch}}` into `{{release_branch}}`.
- Write repository artifacts (code, commits, docs, issues, pull requests) in English.
- Issue & worktree: start from an issue (`sh scripts/dev/start.sh <n>` or `--new ... --body-file <file>`) and work in its worktree. Use `sh scripts/dev/milestone.sh` for multi-PR work.
- Commits: use Conventional Commits headers with `Refs #n` (added by the hook). Agent commits end with `Co-Authored-By: <Model> <noreply@vendor>`.
- Pull requests: push and open a draft PR early with `sh scripts/dev/pr.sh --body-file <file>`, which prints the review tier. Agent PR bodies end with `Generated with <tool>`.
- Review: run the agent named by `python3 scripts/check/review_tier.py --pr <n>` and post its verdict with `sh scripts/dev/review.sh <n> --body-file <file>`. Apply findings in one push per round.
- Merge & release: wait for CI with `sh scripts/dev/ci.sh [<n>]`, queue auto-merge and clean up with `sh scripts/dev/finish.sh <n>`, and open release PRs with `sh scripts/dev/release.sh`. Never merge locally or push/force-push protected branches; on conflict merge the base branch instead of rebasing.
- Local setup & state: enable hooks with `sh scripts/dev/setup.sh`; check drift with `python3 scripts/check/standard.py` against `.standard.toml`.
<!-- standard:end workflow -->

<!-- standard:begin agents -->
## Agents

- `AGENTS.md` is the canonical rule file; `CLAUDE.md` imports it for Claude Code.
- `.agents/roles/` holds harness-neutral role prompts. `python3 scripts/agents/render.py --write` generates the targets configured in `.standard.toml` (`agents`). Edit roles, never generated files; CI checks drift.
- Review tier (`reviewer-light`, `reviewer-standard`, `reviewer-deep`) comes from the diff; never lower it in a pull request.
<!-- standard:end agents -->
