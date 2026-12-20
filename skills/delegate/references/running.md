# Running units

Command-line flags, execution loop, background jobs, unit contracts, batches, and commit trailers. See [SKILL.md](../SKILL.md) for the workflow.

## Command reference

```sh
python3 scripts/delegate.py <easy|medium|hard> --prompt-file <handoff.md> --cwd <worktree> \
  [--engine opencode|codex|claude|agy] [--plan <profile>] \
  [--scope <name> | --write <path>... --read <path>...] [--check "<cmd>"] \
  [--no-read-block] [--model <m>] [--effort <e>] \
  [--max-attempts <n>] [--timeout <s>] [--max-retries <n>] [--max-wait <s>] \
  [--read-only | --explore] [--continue <id>] [--review auto|always|never] \
  [--commit "<subject>" [--commit-body <text>] [--co-author "<Name <email>>"] [--fixes <id>]... [--orchestrator <name>]] \
  [--allow-domain <host>]... [--permission-mode auto|acceptEdits|dontAsk] [--max-budget-usd <n>] \
  [--no-sandbox] [--allow-paid] [--allow-nested] [--allow-gh] \
  [--submit] [--json] [--full] [--no-ledger] [--no-handoff] [--dry-run]

python3 scripts/delegate.py --unit <contract.toml> [override flags]
python3 scripts/delegate.py --batch <dir or files> [--parallel N] [--submit]
python3 scripts/delegate.py --jobs | --wait <job> | --collect <job> | --cancel <job> | --retry <job>
python3 scripts/delegate.py --show-tiers | --show-models | --next <tier> | --trailers <id>
python3 scripts/delegate.py --replay <id> [--setup "<cmd>"]
python3 scripts/delegate.py --validate-scopes [--cwd <repo>]
python3 scripts/scope.py --validate [--cwd <repo>]
```

`--validate-scopes` and `scope.py --validate` check `.agent-scopes.toml` statically. Both are no-ops when the file is absent, exit `0` when valid, and print errors to stderr with exit `2` when invalid (bad TOML, unknown keys, wrong types, empty scopes, absolute or `..` paths, `.git`/`.agent-delegate`, missing paths, duplicates, or `read` paths covered by `write`).

## Execution loop & exit codes

1. **Anti-recursion & environment guard:** `delegate.py` sets `DELEGATE_ACTIVE=1`, increments `DELEGATE_DEPTH`, and strips `DELEGATE_GH_TOKEN`, `GH_TOKEN` and `GITHUB_TOKEN` from engine subprocesses unless `--allow-gh` (or `allow_gh = true` in a unit contract) opts in; with sandboxing on it also strips `SSH_AUTH_SOCK` and `DBUS_SESSION_BUS_ADDRESS`. It warns on stderr when unrelated secret variables (such as `AWS_SECRET_ACCESS_KEY` or `OPENAI_API_KEY`) are inherited, naming variables only. Nested delegation refuses with exit `2` unless `--allow-nested` is passed.
2. **Guard & check loop:** After each round, changes outside `write` fail immediately (exit `4`). If `--check` is set, the command runs outside the sandbox; failures feed filtered error output back to the same engine session up to `--max-attempts` (default `3`), stopping early (`no_progress`) on duplicate failure signatures (exit `5`).
3. **Timeouts & transient errors:** Past `--timeout` (default `1800`s), the engine is stopped and resumed once with a wrap-up prompt (exit `124` if still running). Transient network/rate-limit errors retry with backoff (`--max-retries`, `--max-wait`), then fall back to the next model in the routing profile.
4. **Unit review:** `--review auto` (default for `hard` units) runs a fresh read-only session over the diff (`review_failed` exits `7`).
5. **ACP transport:** A provider with `transport = "acp"` runs each round over the engine's ACP server in the same sandbox (see [engines.md](engines.md#acp-transport-opt-in)). Permission requests outside the scope are rejected and listed under `permissions (acp)` in the report; the exit codes are the same as for the CLI transport.
6. **Commit:** `--commit` stages the changed files plus `.agent-delegate/ledger.jsonl`, `.agent-delegate/.gitignore`, and `.agent-delegate/handoffs/<sha>.md`. It refuses protected branches (`main`, `master`, `dev`, `develop`, `milestone/*`, and `integration_branch`/`release_branch` from `.standard.toml`) with exit `6`.

## Background jobs and batches

- Add `--submit` to detach long units or batches (`> 2` minutes) and get a job ID immediately, then run `--wait <job>` in a background shell (or inspect with `--collect <job>`, `--jobs`, `--cancel <job>`, `--retry <job>`).
- `--batch` runs `*.toml` unit contracts ([templates/unit.toml](../templates/unit.toml)) in `depends_on` order, up to `--parallel N` at once, never running two units in the same worktree or with overlapping write paths.

## Repo-standard integration

`delegate.py` does not duplicate repository workflow or PR policy:

- Create worktrees and branches with `sh scripts/dev/start.sh`.
- Repository `commit-msg` hooks automatically add `Refs #n` from `<type>/<n>-<slug>` branches and validate `Co-Authored-By:` case-insensitively.
- `scripts/check/docs.py` ignores `.agent-delegate/` and `scripts/check/review_tier.py` classifies `.agent-delegate/*` as `light`.
- `scripts/check/standard.py` validates `.agent-scopes.toml` in CI and fails with exit `1` when it is invalid; run `python3 scripts/scope.py --validate` or `python3 scripts/delegate.py --validate-scopes` to check it locally.
- Open PRs with `sh scripts/dev/pr.sh`, run formal PR review at `review_tier.py` tier, and merge with `sh scripts/dev/finish.sh`.
