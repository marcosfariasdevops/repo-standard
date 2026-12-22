# GitHub configuration

`scripts/forge/github.sh` treats GitHub settings as code, derived from `.standard.toml`.

```mermaid
flowchart LR
    A[".standard.toml"] --> B["github.sh setup"]
    B --> C["Repository settings"]
    B --> D["Labels"]
    B --> E["Rulesets: dev/master + milestone/*"]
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
- rulesets (skipped when `rulesets = false`):
  - `repo-standard` for `integration_branch` and `release_branch`: require pull requests, required status checks from `required_checks`, resolved review threads, block deletion and non-fast-forward (force) pushes, empty `bypass_actors` when `enforce_admins = true`;
  - `repo-standard-milestones` for `milestone/*`: same protections without `deletion`, so finished milestone branches can be deleted on merge or cleanup.

PR templates and issue templates are managed files copied by `standard.py sync`, not API calls.

## Audit

```sh
sh scripts/forge/github.sh audit
```

It compares repository settings, labels and the `repo-standard` / `repo-standard-milestones` rulesets with `.standard.toml` and exits 1 on divergence. Run it locally after setup and in a scheduled job if desired. `setup` requires admin permission on the repository; `audit` needs read access to rulesets and repository settings. With `rulesets = false`, `audit` skips the ruleset check and prints a notice.

## Private GitHub Free repositories

Private repositories on GitHub Free do not support repository rulesets: the rulesets API returns HTTP 403. Set these optional keys in `.standard.toml` to use the standard without rulesets, auto-merge or automatic branch deletion:

```toml
rulesets = false
auto_merge = false
delete_head_branch = false
```

`rulesets = false` makes `github.sh setup` and `github.sh audit` skip all `/rulesets` API calls. Repository settings, the default branch and labels are still applied and audited. Without the key, `rulesets` defaults to `true`.

Without rulesets nothing protects `integration_branch` from deletion, and it is the head branch of every release pull request. Set `delete_head_branch = false` too, or the merge of a release deletes it. Merged branches then stay on GitHub until someone deletes them.

`auto_merge = false` makes `finish.sh` wait for the required checks and merge the pull request directly instead of queuing a GitHub auto-merge. Without `--wait`, it exits with an error if checks are still pending. Without the key, `auto_merge` defaults to `true`.

## What GitHub cannot enforce alone

Rulesets cannot check branch names or PR body text. The required `check` job runs `scripts/check/pr_policy.py` for the branch pattern, base branch, `Closes #n` and optional tool attribution. Commit headers and `Refs #n` are checked by `scripts/check/commits.sh`.

Dependabot cannot follow those rules. `pr_policy.py` accepts a `dependabot/...` branch into `integration_branch` when GitHub names Dependabot as the author of the pull request, and `commits.sh` asks only for a valid header in its commits, so set `commit-message.prefix` in `dependabot.yml`. The review gate applies as usual. Dependabot opens security updates against the default branch, and those fail: apply them to `integration_branch`. An update of an action in a managed workflow fails as drift: make it in the standard.

 The `review` status is published by `.github/workflows/review.yml` from the base commit's copy of the tier logic.
