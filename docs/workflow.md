# Workflow

The flow is deliberately small. Agents own the implementation; scripts and GitHub enforce the shared boundaries.

## Flow

1. File an issue if none exists. Small requests have one issue, one branch and one pull request.
2. Branch `<type>/<n>-<slug>` from `dev`. Use `sh scripts/dev/start.sh <n>` (or `--new "<title>" --body-file <file>`) to create or continue the issue worktree.
3. Commit by logical step with Conventional Commits, `Refs #n` and a `Co-Authored-By: <model> <noreply@vendor>` trailer like Anthropic's format, for example `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`. The commit-msg hook adds `Refs #n` from the branch and refuses a missing or malformed attribution trailer; CI checks the range. Name the model and vendor that actually wrote the commit.
4. Push and open a draft PR with `sh scripts/dev/pr.sh --body-file <file>`. The script adds `Closes #n`, chooses `dev` or the issue's milestone branch as base, and prints the review tier. Agent-written bodies end with a line naming the generating tool.
5. CI runs `check`. Run the reviewer agent named by `python3 scripts/dev/review_tier.py --pr <n>`, post its comment review with `gh pr review <n> --comment --body-file <file>`, and apply findings in one push.
6. Mark the PR ready, run `sh scripts/dev/finish.sh <n>`, and let GitHub auto-merge once `check` and `review` pass on the head. Run `finish.sh` again or with `--wait` to remove the worktree/branch, fast-forward `dev` and close an issue left open by a milestone merge.
7. Never merge locally, never push directly to `dev`, `master` or a milestone branch, never force-push one of those branches. On a conflict merge the base into the branch; do not rebase a pushed branch.
8. Merge `dev` into `master` only by pull request, only when asked.

## Milestones

Use a milestone when a request needs more than one pull request, parallel work, or independent parts. A simple request stays a single issue and PR.

- `sh scripts/dev/milestone.sh start <m>` creates `milestone/<m>-<slug>` from `dev`.
- Issues in that milestone branch from the milestone branch and open PRs into it.
- `sh scripts/dev/milestone.sh sync <m> --body-file <file>` opens `dev` into the milestone branch.
- `sh scripts/dev/milestone.sh finish <m> --body-file <file>` opens the draft PR from the milestone branch into `dev`.
- `finish.sh` refuses to queue the milestone's merge while the milestone has open issues.

## Local tools

`setup.sh` enables `scripts/hooks`. The hooks run the fast checks; CI is authoritative. `ci.sh` waits for checks and prints failed logs. `finish.sh --sweep` removes clean merged worktrees/branches whose remote branch is gone and keeps dirty or unmerged work.

See [testing.md](testing.md) and [review.md](review.md).
