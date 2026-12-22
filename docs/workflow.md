# Workflow

The flow is deliberately small. Agents own the implementation; scripts and GitHub enforce the shared boundaries.

A complete request runs the full flow without asking for manual approval at each step: file or reuse the issue, create the branch and worktree, commit, open the pull request, run the review, and merge when the checks pass. Ask only when the request is ambiguous, destructive, or needs a decision outside its scope. When the request asks for release, include the `dev` to `master` pull request in the same run.

## Flow

```mermaid
flowchart TD
    A["Issue exists"] --> B["start.sh: worktree + branch from dev"]
    B --> C["Commit with hooks"]
    C --> D["pr.sh: push draft PR + print review tier"]
    D --> E["CI: check"]
    D --> F["review_tier.py + reviewer agent"]
    E --> G{"check and review pass?"}
    F --> G
    G -->|No, findings| H["Apply fixes and push"]
    H --> E
    H --> F
    G -->|Yes| I["gh pr ready"]
    I --> J["finish.sh: queue auto-merge"]
    J --> K["GitHub merges PR"]
    K --> L["GitHub deletes remote branch"]
    K --> M["finish.sh: cleanup local"]
    M --> N["Remove clean worktree + local branch"]
    M --> O["Fast-forward local dev"]
    M --> P["Close linked issue"]
```

1. File an issue if none exists. Small requests have one issue, one branch and one pull request.
2. Branch `<type>/<n>-<slug>` from `dev`. Use `sh scripts/dev/start.sh <n>` (or `--new "<title>" --body-file <file>`) to create or continue the issue worktree.
3. Commit by logical step with Conventional Commits and `Refs #n`. The `commit-msg` hook adds `Refs #n` from the branch; agent commits end with `Co-Authored-By: <Model> <noreply@vendor>`. Malformed `Co-Authored-By` trailers are always rejected; `require_attribution = true` in `.standard.toml` makes agent attribution mandatory on every commit and PR.
4. Push and open a draft PR with `sh scripts/dev/pr.sh --body-file <file>`. The script adds `Closes #n`, chooses `dev` or the issue's milestone branch as base, and prints the review tier. Agent-written bodies end with a line naming the generating tool (`Generated with <tool>`).
5. CI runs `check`. Run the reviewer agent named by `python3 scripts/check/review_tier.py --pr <n>`, post its comment review with `sh scripts/dev/review.sh <n> --body-file <file>`, and apply findings in one push.
6. Mark the PR ready, run `sh scripts/dev/finish.sh <n>`, and let GitHub auto-merge once `check` and `review` pass on the head. Run `finish.sh` again or with `--wait` to remove the worktree/branch, fast-forward `dev` and close an issue left open by a milestone merge.
7. Never merge locally, never push directly to `dev`, `master` or a milestone branch, never force-push one of those branches. On a conflict merge the base into the branch; do not rebase a pushed branch.
8. Merge `dev` into `master` only by pull request via `sh scripts/dev/release.sh`. Include it in the same run when the request asks for release; otherwise wait for that request.

## Branch and worktree cleanup

```mermaid
flowchart TD
    A["PR merged on GitHub"] --> B["GitHub deletes head branch"]
    B --> C["finish.sh or finish.sh --sweep"]
    C --> D["git fetch --prune origin"]
    D --> E{"Protected, main checkout, dirty or unmerged?"}
    E -->|Yes| F["Keep worktree and branch"]
    E -->|No| G["Remove worktree + delete local branch"]
    F --> H["Fast-forward local dev"]
    G --> H
    H --> I{"Command"}
    I -->|pr| J["Close linked issue"]
    I -->|sweep| K["Done without issue close"]
```

Remote branch deletion comes from GitHub's `delete_branch_on_merge` setting. `finish.sh` never runs `git push --delete`; `git fetch --prune` removes the stale remote-tracking reference. With `delete_head_branch = false` (see [forge.md](forge.md)) the remote branches stay, so `finish.sh --sweep` finds nothing until someone deletes them. Local cleanup skips `dev`, `master` and `milestone/*` branches.

## Milestones

Use a milestone when a request needs more than one pull request, parallel work, or independent parts. A simple request stays a single issue and PR.

```mermaid
flowchart LR
    A["dev"] --> B["milestone.sh start: milestone/m-slug"]
    B --> C["Issue branch A"]
    B --> D["Issue branch B"]
    C --> E["PR into milestone/m-slug"]
    D --> E
    E --> F["milestone.sh finish: PR into dev"]
    F --> G["finish.sh checks no open issues"]
    G --> H["Merge into dev"]
```

- `sh scripts/dev/milestone.sh start <m>` creates `milestone/<m>-<slug>` from `dev`.
- Issues in that milestone branch from the milestone branch and open PRs into it.
- `sh scripts/dev/milestone.sh sync <m> --body-file <file>` opens `dev` into the milestone branch.
- `sh scripts/dev/milestone.sh finish <m> --body-file <file>` opens the draft PR from the milestone branch into `dev`.
- `finish.sh` refuses to queue the milestone's merge while the milestone has open issues.

## Local tools

`setup.sh` enables `scripts/hooks`. The hooks run the fast checks; CI is authoritative. `ci.sh` waits for checks and prints failed logs. `review.sh` computes tiers or validates and posts verdicts. `release.sh` opens the `dev` into `master` release PR. `finish.sh --sweep` removes clean merged worktrees/branches whose remote branch is gone and keeps dirty or unmerged work. Shared `.standard.toml` lookups live in `scripts/lib/config.py`.

See [testing.md](testing.md) and [review.md](review.md).
