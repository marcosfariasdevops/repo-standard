# GitHub configuration

`scripts/forge/github.sh` treats GitHub settings as code, derived from `.standard.toml`.

```mermaid
flowchart LR
    A[".standard.toml"] --> B["github.sh setup"]
    B --> C["Repository settings"]
    B --> D["Labels"]
    B --> E["Ruleset: dev, master, milestone/*"]
    C --> F["GitHub"]
    D --> F
    E --> F
    A --> G["github.sh audit"]
    F --> G
    G --> H{"Matches desired state?"}
    H -->|Yes| I["exit 0"]
    H -->|No| J["exit 1"]
```

## Setup

```sh
sh scripts/forge/github.sh setup
```

It applies, idempotently, through `gh api`:

- repository settings: auto-merge allowed, delete head branch on merge, merge commits only (no squash/rebase), default branch `master`, created from `dev` if missing;
- labels `review:light`, `review:standard`, `review:deep`, `bug`, `enhancement`, `documentation`;
- ruleset `repo-standard` for `dev`, `master` and `milestone/*`:
  - require pull requests;
  - required status checks `check` and `review`;
  - resolved review threads;
  - block deletion and non-fast-forward (force) pushes;
  - empty `bypass_actors`, so repository administrators are subject to the ruleset too.

PR templates and issue templates are managed files copied by `standard.py sync`, not API calls.

## Audit

```sh
sh scripts/forge/github.sh audit
```

It compares repository settings, labels and the `repo-standard` ruleset with `.standard.toml` and exits 1 on divergence. Run it locally after setup and in a scheduled job if desired. `setup` requires admin permission on the repository; `audit` needs read access to rulesets and repository settings.

## What GitHub cannot enforce alone

Rulesets cannot check branch names or PR body text. The required `check` job runs `scripts/check/pr_policy.py` for the branch pattern, base branch, `Closes #n` and the generated-by line. Commit headers and `Refs #n` are checked by `scripts/check/commits.sh`. The `review` status is published by `.github/workflows/review.yml` from the base commit's copy of the tier logic.
