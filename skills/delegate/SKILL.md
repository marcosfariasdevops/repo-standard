---
name: delegate
description: Hand bounded coding tasks from any orchestrator (Antigravity, OpenCode, Codex, Claude Code, or CLI) to an implementer engine (OpenCode, Codex, Claude Code, or the Antigravity CLI `agy`) at a tier's model, held to a file scope in its own worktree, with check/fix retries, unit review, ledger tracking, and repo-standard git workflow integration. Use for /delegate, or when splitting planning/review from bounded implementation on cheaper, free, or specialized models.
---

# delegate

Orchestrator plans, settles design, and reviews; an implementer engine (`opencode`, `codex`, `claude`, or `agy`) explores, writes code, runs checks, fixes failures, and leaves clean changes on the unit's branch. Paths below are relative to this skill's directory. Requires Python 3.11+, Git, and at least one engine (`opencode` + `bwrap`, `codex`, `claude`, or `agy` + `bwrap`). Details: [references/engines.md](references/engines.md) and [references/running.md](references/running.md).

## When to delegate

Delegate when the code to write is much larger than the handoff, a command can verify completion (`--check`), and visual screenshot iteration is not required. Keep requirements, cross-module contracts, and user decisions on the orchestrator side.

## Tiers

| Tier | Task |
| --- | --- |
| `easy` | Mechanical, spelled out across 1–2 files: rename, format, constant, small fix with known line. |
| `medium` | One module, behaviour and interface given, tests exist or are named. |
| `hard` | Several modules, concurrency, migrations, security, or public API with design and cause settled. Reviewed in a fresh session by default. |

Pick the lowest tier that fits every requirement; one doubt moves it up. Check active models with `python3 scripts/delegate.py --show-tiers`.

## Workflow (with `repo-standard`)

1. **Read repo rules.** Read `AGENTS.md` (and `CLAUDE.md` when present) for branch, commit, and review gates. Engines read `AGENTS.md` directly; repeat only non-obvious instructions.
2. **Explore by delegation (optional).** Fill [templates/explore.md](templates/explore.md) and run `--explore` for a short JSON summary without loading full files into the orchestrator's context.
3. **Create issue & worktree.** Use `sh scripts/dev/start.sh <n>` (or `--new ... --body-file <file>`) so each writing unit has its own `<type>/<n>-<slug>` branch and worktree.
4. **Write handoff & scope.** Fill [templates/handoff.md](templates/handoff.md) with goal, `--write`/`--read` scope (or named `--scope` in `.agent-scopes.toml`), interface, edge cases, and done-when `--check` command. For multi-unit plans, write [templates/unit.toml](templates/unit.toml) contracts with `depends_on`.
5. **Run.**
   ```sh
   python3 scripts/delegate.py <easy|medium|hard> --prompt-file <handoff.md> --cwd <worktree> \
     [--engine opencode|codex|claude|agy] [--scope <name> | --write <path>... --read <path>...] \
     --check "<cmd>" [--continue <explore-id>] [--commit "<subject>" [--co-author "Name <email>"]]
   ```
   For long runs (`> 2` min), add `--submit` and wait in a background shell via `--wait <job>`. Multiple units run via `--batch <dir> [--parallel N]`.
6. **Act on status.**
   - `passed` / `unchecked` (exit `0`): accept and inspect changed files (or `ledger.py show <id> --diff` for risky code).
   - `check_failed` / `no_progress` (exit `5`): fix small issues directly, sharpen handoff, or escalate one tier up (`--next <tier>` / `on_fail = "next-tier"`).
   - `review_failed` (exit `7`): check blocking findings and fix or escalate.
   - `scope_breach` (exit `4`): adjust scope or split the unit.
   - `persisted` (exit `4`, agy): the run's own conversation held a symlink, executable, special file, config name, or a SQLite db that is invalid or holds a schema row agy does not write (trigger, view, virtual table, `CHECK`, `DEFAULT` expression, expression index, unknown table); delegate copied none of it back to `~/.gemini/antigravity-cli` (the run's state is private to it) and made no commit. Treat the handoff as hostile and inspect the diff, unless the message says `schema drift`: then agy was updated and only added tables or indexes, so re-pin `AGY_DB_SCHEMA` with `python3 skills/delegate/scripts/agy_schema.py <db>` (see `references/engines.md`). A sandboxed run on an agy version other than the pinned one exits `3` before any round with the same remedy. Your own interactive agy sessions are never touched.
   - `engine_error` / `timeout` (other / `124`): inspect stderr or switch profile/engine.
   - `commit not made` (exit `6`): on protected branch (`dev`, `master`, `main`, `milestone/*`) or git hook rejected.
7. **Ship via `repo-standard`.** Open draft PR with `sh scripts/dev/pr.sh --body-file <file>`, run the formal PR review named by `scripts/check/review_tier.py --pr <n>`, wait for CI (`sh scripts/dev/ci.sh <n>`), and merge/clean up with `sh scripts/dev/finish.sh <n>`.

## Rules

- Never delegate user decisions, credentials, pushes, merges, or releases.
- One unit, one worktree, one engine session at a time; never let two runs write the same paths.
- Nested delegation (`DELEGATE_DEPTH >= 1`) is blocked by default to prevent recursive loops (`--allow-nested` overrides).
- Keep `.agent-delegate/handoffs/<sha256>.md` committed with `.agent-delegate/ledger.jsonl` for `--replay` and `compare`; `.agent-delegate/runs/` stays gitignored. Pass `--no-handoff` only for sensitive prompts.
