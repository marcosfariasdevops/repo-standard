# Testing and checks

CI is the gate. The workflow is `.github/workflows/ci.yml`; a pull request merges only when every check in `required_checks` of `.standard.toml` passes, at least these two:

- `check`: commit policy, PR policy, secret scan, docs links, lint, standard drift and the stack gate.
- `review`: the review gate in `.github/workflows/review.yml`, which reads `review_tier.py` and verifies a verdict on the current head.

## Local

```sh
sh scripts/dev/setup.sh
sh scripts/check/commits.sh origin/{{integration_branch}}..HEAD
sh scripts/check/secrets.sh origin/{{integration_branch}}..HEAD
python3 scripts/check/docs.py
sh scripts/check/lint.sh
python3 scripts/check/standard.py
sh scripts/check/gate.sh
```

Hooks in `scripts/hooks/` run the equivalent fast checks on commit and push. `git push --no-verify` bypasses hooks, not CI. The stack gate is `scripts/check/stack.sh` when present; a profile may ship one. Put stack-specific test, lint and compile rules there.

## Review tiers

`python3 scripts/check/review_tier.py --pr <n>` prints `tier=`, `agent=`, `reason=`, `review=` and `since=`. It labels the pull request `review:<tier>`:

| Tier | Agent | Scope |
| --- | --- | --- |
| light | `reviewer-light` | docs, tests, templates and low-risk files |
| standard | `reviewer-standard` | application code and scripts |
| deep | `reviewer-deep` | security, schemas, data formats, public API, build, CI, hooks, agent and forge scripts |

Paths match `.standard.toml` `[review]` arrays first; a path above the request's tier wins. Unknown paths count as standard. After an approving verdict names a commit, the next round reviews only the diff since that commit at the tier of what changed, at least light. `skip` is available only when a repo configures `[review] skip`; it is off by default.

The gate posts a commit status `review` for the current head. A new push needs a new verdict. `scripts/dev/finish.sh` checks the same state before merging. With rulesets, GitHub refuses a merge without the required checks. With `rulesets = false` GitHub enforces nothing, so do not merge by hand before they pass.
