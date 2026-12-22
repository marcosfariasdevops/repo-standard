# Review tiers

`python3 scripts/check/review_tier.py --pr <n>` computes the tier from the changed paths and labels the PR `review:<tier>` (replacing stale `review:*` labels).

```mermaid
flowchart TD
    A["PR opened or pushed"] --> B["review_tier.py: changed paths + labels"]
    B --> C{"Highest matching tier"}
    C -->|light| D["reviewer-light"]
    C -->|standard| E["reviewer-standard"]
    C -->|deep| F["reviewer-deep"]
    D --> G["Post verdict on current head"]
    E --> G
    F --> G
    G --> H["review.yml: review_gate.py"]
    H --> I{"Approve verdict for head?"}
    I -->|Yes| J["review status = success"]
    I -->|No| K["review status = failure"]
    J --> L["finish.sh queues auto-merge"]
    K --> M["Push fix: new head needs new verdict"]
    M --> A
    L --> N["GitHub merges when check + review pass"]
```

| Tier | Agent | Typical paths |
| --- | --- | --- |
| light | `reviewer-light` | docs, tests, templates, low-risk repository files |
| standard | `reviewer-standard` | application code and ordinary scripts |
| deep | `reviewer-deep` | security/auth/secrets, schema/migrations, data formats, public API/contracts, build, CI, hooks, agent and forge scripts, release/packaging, infrastructure |

The highest path wins; unknown paths count as standard. Repos extend defaults with `[review] deep`, `light` and optional `skip` arrays in `.standard.toml`. `skip` is off by default.

## Rounds

A verdict names a commit and a tier. After an approving verdict names a commit, the next round reviews only what changed after that commit, in the files the PR changes, at the tier of that delta, at least light. `review_tier.py --pr <n>` prints `review=<tier>`, matching `agent=<agent>`, and `since=<commit>` when that applies. A `request changes` verdict does not narrow the round tier. A push after the verdict needs a new verdict on the new head.

## Verdict format

The first line is exact:

```text
Verdict: approve|request changes, reviewed by <model>, round <r>, risk low|high, tier light|standard|deep, commit <sha>
```

The body lists findings with `path:line`, marks them **blocking** or **nit**, and ends with `## Merge Danger`, `**Door:**`, `**Blast Radius:**`. Reviewers post as a comment (via `sh scripts/dev/review.sh <n> --body-file <file>`) because the PR author's account cannot approve its own PR on GitHub.

## Formal gate

`.github/workflows/review.yml` runs on `pull_request` and `pull_request_review`, checks out the base commit (so a PR cannot lower its own tier), runs `scripts/check/review_gate.py`, and publishes commit status `review` on the PR head. On an initial bootstrap PR, when the base commit has neither `review_gate.py` nor `.standard.toml`, `review.yml` falls back to checking out the PR head once so adoption PRs can still be gated and merged. With rulesets, GitHub requires `check` and `review`. `finish.sh` runs the same gate before queuing auto-merge. Trusted reviews from the PR author or repository collaborators (`OWNER`, `MEMBER`, `COLLABORATOR`) satisfy the gate. With rulesets, GitHub refuses the merge until the status exists and passes; with `rulesets = false` only `finish.sh` does.

See [agents.md](agents.md).
