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

- repository settings derived from `.standard.toml`: `auto_merge`, `delete_head_branch`, `merge_method` (`merge`, `squash` or `rebase`), default branch `release_branch` (created from `integration_branch` if missing);
- labels `review:light`, `review:standard`, `review:deep`, `bug`, `enhancement`, `documentation`;
- ruleset `repo-standard` for `integration_branch`, `release_branch` and `milestone/*`:
  - require pull requests;
  - required status checks from `required_checks`;
  - resolved review threads;
  - block deletion and non-fast-forward (force) pushes;
  - empty `bypass_actors` when `enforce_admins = true`.

PR templates and issue templates are managed files copied by `standard.py sync`, not API calls.

## Audit

```sh
sh scripts/forge/github.sh audit
```

It compares repository settings, labels and the `repo-standard` ruleset with `.standard.toml` and exits 1 on divergence. Run it locally after setup and in a scheduled job if desired. `setup` requires admin permission on the repository; `audit` needs read access to rulesets and repository settings.

## What GitHub cannot enforce alone

Rulesets cannot check branch names or PR body text. The required `check` job runs `scripts/check/pr_policy.py` for the branch pattern, base branch, `Closes #n` and optional tool attribution. Commit headers and `Refs #n` are checked by `scripts/check/commits.sh`. The `review` status is published by `.github/workflows/review.yml` from the base commit's copy of the tier logic.
