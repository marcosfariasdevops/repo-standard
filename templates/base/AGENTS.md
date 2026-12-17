# AGENTS.md

Shared instructions for every coding agent in this repository.

<!-- standard:begin workflow -->
## Workflow

- Forge: GitHub (`gh`). Integration branch: `{{integration_branch}}`; release branch: `{{release_branch}}`.
- A complete request runs the full flow without asking for manual approval at each step: file or reuse the issue, create the branch and worktree, commit, open the pull request, run the review, and merge when the checks pass. Ask only when the request is ambiguous, destructive, or needs a decision outside its scope.
- File an issue first if there is none. `sh scripts/dev/start.sh --new "<type>(<scope>): <title>" --body-file <file>` files it; `sh scripts/dev/start.sh <n>` makes or reuses the issue's worktree and branch `<type>/<n>-<slug>` from `{{integration_branch}}`.
- Work in a worktree for parallel work. Never switch branches in a checkout another agent uses.
- A request that needs several pull requests, parallel work or independent parts uses a milestone integration branch `milestone/<m>-<slug>`. Its issues branch from it and make pull requests into it; `sh scripts/dev/milestone.sh finish <m> --body-file <file>` opens the final pull request into `{{integration_branch}}`, and `sh scripts/dev/finish.sh` refuses it while an issue is open.
- Commit at each step with Conventional Commits headers (`type(scope): summary`) and `Refs #n`. The commit-msg hook adds `Refs #n` from the branch; CI checks the range.
- Commit attribution: every non-merge commit ends with a `Co-Authored-By: <model> <noreply@vendor>` trailer naming the model and vendor noreply address, like Anthropic's format: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`. Use the model and vendor that actually wrote the commit; never copy another's. The commit-msg hook and CI refuse a commit without it.
- Push and open a draft pull request early: `sh scripts/dev/pr.sh --body-file <file>` opens one into `{{integration_branch}}` or the issue's milestone branch, adds `Closes #n` when missing, and prints the review tier. A body written by an agent ends with a line naming the tool, for example `Generated with Claude Code`.
- Review: CI's `review` gate requires a verdict on the current head. Run the agent named by `python3 scripts/dev/review_tier.py --pr <n>` (`reviewer-light`, `reviewer-standard` or `reviewer-deep`), post its comment review with `gh pr review <n> --comment --body-file <file>`, and apply findings in one push per round. A new push invalidates the old verdict. The verdict's first line is `Verdict: approve|request changes, reviewed by <model>, round <r>, risk low|high, tier <tier>, commit <sha>`.
- Merge only on GitHub through `sh scripts/dev/finish.sh <n>` once the pull request is ready and reviewed. It queues auto-merge; GitHub merges when `check` and `review` pass on the head. Never merge locally, never push directly to a protected branch, never force-push a protected branch. On a conflict, merge the base branch into the branch; do not rebase a pushed branch.
- Local gates: `sh scripts/dev/setup.sh` enables the hooks (`scripts/hooks`: Conventional Commits + `Refs #n`, secret scan, pre-push fast checks). `sh scripts/dev/ci.sh [<n>]` waits for CI and prints failed steps. Hooks are convenience; the required CI checks are the gate.
- Inspect current state with `python3 scripts/check/standard.py`; managed files and `<!-- standard:begin ... -->` blocks are changed in the standard, not here. `.standard.toml` records the repo's profile, branches and owned blocks.
- Release: merge `{{integration_branch}}` into `{{release_branch}}` only by pull request. Include it in the same run when the request asks for release; otherwise wait for that request. Never move `{{release_branch}}` by direct push.
<!-- standard:end workflow -->

<!-- standard:begin agents -->
## Agents

- `AGENTS.md` is the portable source for every agent. `CLAUDE.md` imports it for Claude Code; other tools read `AGENTS.md` directly.
- Role prompts live in `.agents/roles/`. `python3 scripts/agents/render.py --write` generates `.claude/agents/`, `.codex/agents/`, `.agents/agents/` and Antigravity `.agents/rules/`; edit the role, never the generated files. CI runs `--check`.
- Review roles: `reviewer-light` (light), `reviewer-standard` (standard), `reviewer-deep` (deep). The tier comes from the diff; never lower it in the pull request.
- A subagent gets the issue number or link, worktree path, files in scope, how to check (CI) and what to report. Do not give a role information its prompt says is hidden.
<!-- standard:end agents -->
